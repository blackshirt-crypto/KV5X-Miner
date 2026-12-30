
#pragma once

// Splits HOST:PORT, with an optional stratum+tcp:// or http:// in front.
// Also used when the config is loaded, so typos show up at startup.
std::pair<std::string,std::string> split_endpoint(std::string endpoint) {
    const std::string stratum_prefix="stratum+tcp://";
    const std::string http_prefix="http://";

    if(endpoint.rfind(stratum_prefix,0)==0)
        endpoint.erase(0,stratum_prefix.size());

    if(endpoint.rfind(http_prefix,0)==0)
        endpoint.erase(0,http_prefix.size());

    require(
        endpoint.find_first_of("\r\n")==std::string::npos,
        "Invalid endpoint"
    );

    auto pos=endpoint.rfind(':');

    require(
        pos!=std::string::npos,
        "Endpoint must be HOST:PORT, for example pool.example.com:3333"
    );

    auto host=endpoint.substr(0,pos);
    auto port=endpoint.substr(pos+1);

    if(host.size()>2 &&
       host.front()=='[' &&
       host.back()==']') {
        host=host.substr(1,host.size()-2);
    }

    require(
        !host.empty() &&
        !port.empty() &&
        port.find_first_not_of("0123456789")==std::string::npos,
        "Endpoint must be HOST:PORT, with a number for the port"
    );

    require(port.size()<=5,"Invalid port");
    auto port_number=std::stoul(port);

    require(
        port_number>0 && port_number<=65535,
        "Invalid port"
    );

    return {host,port};
}

class Socket {
#ifdef _WIN32
    using Handle=SOCKET;
    using SockLen=int;

    static constexpr Handle invalid=INVALID_SOCKET;

    static void initialize_network() {
        struct Runtime {
            Runtime() {
                WSADATA data{};
                require(
                    WSAStartup(MAKEWORD(2,2),&data)==0,
                    "Winsock initialization failed"
                );
            }

            ~Runtime() {
                WSACleanup();
            }
        };

        static Runtime runtime;
        (void)runtime;
    }

    static void close_handle(Handle f) {
        closesocket(f);
    }

    static bool retryable() {
        int e=WSAGetLastError();

        return e==WSAEWOULDBLOCK ||
               e==WSAEINPROGRESS ||
               e==WSAEINTR;
    }

    static bool set_nonblocking(Handle f) {
        u_long mode=1;
        return ioctlsocket(f,FIONBIO,&mode)==0;
    }

#else
    using Handle=int;
    using SockLen=socklen_t;

    static constexpr Handle invalid=-1;

    static void initialize_network() {}

    static void close_handle(Handle f) {
        close(f);
    }

    static bool retryable() {
        return errno==EAGAIN ||
               errno==EWOULDBLOCK ||
               errno==EINTR ||
               errno==EINPROGRESS;
    }

    static bool set_nonblocking(Handle f) {
        int flags=fcntl(f,F_GETFL,0);

        return flags>=0 &&
               fcntl(f,F_SETFL,flags|O_NONBLOCK)==0;
    }
#endif

    Handle fd=invalid;
    std::string buf;

    static bool wait(Handle f,bool writing,int ms) {
#ifndef _WIN32
        require(f<FD_SETSIZE,"Socket descriptor exceeds select limit");
#endif

        fd_set ready,errors;

        FD_ZERO(&ready);
        FD_ZERO(&errors);

        FD_SET(f,&ready);
        FD_SET(f,&errors);

        timeval timeout{};
        timeout.tv_sec=ms/1000;
        timeout.tv_usec=(ms%1000)*1000;

#ifdef _WIN32
        const int nfds=0;
#else
        const int nfds=f+1;
#endif

        int result=select(
            nfds,
            writing?nullptr:&ready,
            writing?&ready:nullptr,
            &errors,
            &timeout
        );

        if(result<0 && retryable())
            return false;

        require(result>=0,"Socket select failed");

        return result>0;
    }

    void send_wire(
        const std::string& data,
        unsigned timeout_seconds
    ) {
        size_t offset=0;

        auto deadline=Clock::now()+
            std::chrono::seconds(timeout_seconds);

        while(offset<data.size() && !interrupted) {
            require(
                Clock::now()<deadline,
                "Network send timeout"
            );

            auto chunk=static_cast<int>(
                std::min<size_t>(data.size()-offset,65536)
            );

            auto n=send(
                fd,
                data.data()+offset,
                chunk,
                0
            );

            if(n>0) {
                offset+=static_cast<size_t>(n);
                continue;
            }

            if(n<0 && retryable()) {
                wait(fd,true,100);
                continue;
            }

            throw std::runtime_error("Network send failed");
        }

        require(offset==data.size(),"Network send interrupted");
    }

public:
    Socket(const Socket&)=delete;
    Socket& operator=(const Socket&)=delete;

    ~Socket() {
        if(fd!=invalid)
            close_handle(fd);
    }

    explicit Socket(std::string endpoint) {
        initialize_network();

        const auto [host,port]=split_endpoint(std::move(endpoint));

        addrinfo hints{};
        hints.ai_socktype=SOCK_STREAM;
        hints.ai_family=AF_UNSPEC;

        addrinfo* list=nullptr;

        require(
            getaddrinfo(
                host.c_str(),port.c_str(),&hints,&list
            )==0,
            "DNS lookup failed"
        );

        std::unique_ptr<
            addrinfo,
            decltype(&freeaddrinfo)
        > guard(list,freeaddrinfo);

        for(auto* a=list;
            a && !interrupted;
            a=a->ai_next) {

            Handle f=socket(
                a->ai_family,
                a->ai_socktype,
                a->ai_protocol
            );

            if(f==invalid)
                continue;

            if(!set_nonblocking(f)) {
                close_handle(f);
                continue;
            }

            int result=connect(
                f,a->ai_addr,
                static_cast<SockLen>(a->ai_addrlen)
            );

            if(result!=0 && retryable()) {
                if(wait(f,true,5000)) {
                    int error=0;
                    SockLen len=sizeof(error);

                    result=
                        getsockopt(
                            f,SOL_SOCKET,SO_ERROR,
                            reinterpret_cast<char*>(&error),
                            &len
                        )==0 && error==0
                            ?0:-1;
                }
            }

            if(result==0) {
                int one=1;

                setsockopt(
                    f,IPPROTO_TCP,TCP_NODELAY,
                    reinterpret_cast<const char*>(&one),
                    sizeof(one)
                );

                setsockopt(
                    f,SOL_SOCKET,SO_KEEPALIVE,
                    reinterpret_cast<const char*>(&one),
                    sizeof(one)
                );

                fd=f;
                break;
            }

            close_handle(f);
        }

        require(fd!=invalid,"Connection failed");
    }

    void send_json(const json& j) {
        send_wire(j.dump()+"\n",10);
    }

    bool line(std::string& s,int ms) {
        auto extract=[&]{
            auto p=buf.find('\n');

            if(p==std::string::npos)
                return false;

            s=buf.substr(0,p);
            buf.erase(0,p+1);

            return true;
        };

        if(extract())
            return true;

        if(!wait(fd,false,ms))
            return false;

        char data[16384];

        auto n=recv(fd,data,sizeof(data),0);

        if(n<0 && retryable())
            return false;

        require(n>0,"Pool disconnected");

        buf.append(data,static_cast<size_t>(n));

        require(
            buf.size()<=2*1024*1024,
            "Oversized pool response"
        );

        return extract();
    }

    std::string http(
        const std::string& request,
        unsigned timeout_seconds
    ) {
        send_wire(request,timeout_seconds);

        constexpr size_t max_response=256ULL*1024*1024;

        std::string response;

        size_t header_end=std::string::npos;
        size_t content_length=std::string::npos;

        auto deadline=Clock::now()+
            std::chrono::seconds(timeout_seconds);

        while(!interrupted) {
            require(
                Clock::now()<deadline,
                "RPC response timeout"
            );

            if(!wait(fd,false,100))
                continue;

            char data[65536];

            auto n=recv(fd,data,sizeof(data),0);

            if(n<0 && retryable())
                continue;

            require(n>=0,"RPC receive failed");

            if(n==0)
                break;

            response.append(data,static_cast<size_t>(n));

            require(
                response.size()<=max_response,
                "Oversized RPC response"
            );

            if(header_end==std::string::npos) {
                auto p=response.find("\r\n\r\n");

                if(p==std::string::npos) {
                    require(
                        response.size()<65536,
                        "Oversized HTTP header"
                    );
                    continue;
                }

                header_end=p+4;

                std::istringstream headers(
                    response.substr(0,p)
                );

                std::string line;
                std::getline(headers,line);

                std::istringstream status(line);

                std::string protocol;
                unsigned code=0;

                status>>protocol>>code;

                require(
                    protocol.rfind("HTTP/",0)==0 &&
                    code>=100 && code<=599,
                    "Invalid HTTP response"
                );

                require(
                    code!=401 && code!=403,
                    "RPC authentication rejected"
                );

                while(std::getline(headers,line)) {
                    if(!line.empty() && line.back()=='\r')
                        line.pop_back();

                    auto colon=line.find(':');

                    if(colon==std::string::npos)
                        continue;

                    auto name=line.substr(0,colon);
                    auto value=line.substr(colon+1);

                    std::transform(
                        name.begin(),name.end(),name.begin(),
                        [](unsigned char c){
                            return char(std::tolower(c));
                        }
                    );

                    if(name=="content-length") {
                        content_length=std::stoull(value);

                        require(
                            content_length<=max_response,
                            "RPC body too large"
                        );
                    }

                    if(name=="transfer-encoding") {
                        throw std::runtime_error(
                            "Unexpected HTTP transfer encoding"
                        );
                    }
                }
            }

            if(content_length!=std::string::npos &&
               response.size()-header_end>=content_length)
                break;
        }

        require(
            header_end!=std::string::npos,
            "Incomplete HTTP response"
        );

        if(content_length!=std::string::npos) {
            require(
                response.size()-header_end>=content_length,
                "Truncated RPC response"
            );

            return response.substr(
                header_end,content_length
            );
        }

        return response.substr(header_end);
    }
};
