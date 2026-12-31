#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#endif

#include <randomx.h>
#include <openssl/evp.h>
#include <openssl/rand.h>
#include <fstream>
#include <cctype>
#include <cstdlib>
#include <openssl/sha.h>
#include <nlohmann/json.hpp>
#include <boost/multiprecision/cpp_int.hpp>
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <csignal>
#include <cstdint>
#include <cstring>
#include <deque>
#include <iomanip>
#include <iostream>
#include <limits>
#include <map>
#include <memory>
#include <mutex>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>
#include <cerrno>
#ifndef _WIN32
#include <fcntl.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

using json = nlohmann::json;
using boost::multiprecision::cpp_int;
using Bytes = std::vector<uint8_t>;
using Hash = std::array<uint8_t,32>;
using Header = std::array<uint8_t,80>;
using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
volatile std::sig_atomic_t interrupted = 0;
void signal_stop(int) { interrupted = 1; }

constexpr const char* KV5X_VERSION="1.0.5";

// Fixed point on the official Kvanta5 mainnet chain. The public node 1.0.4
// has the same checkpoint. Work below this height is on a dead branch.
constexpr int64_t MAINNET_CHECKPOINT_HEIGHT=232400;
constexpr const char* MAINNET_CHECKPOINT_HASH=
    "62b349cafd675d40330cc65526f216233bae15e40c2c3b0508d41fd14abe4b52";

#include "terminal_dashboard.h"

template<class... T>
void log(T&&... values) {
    std::ostringstream output;
    (output << ... << values);
    dashboard.message(output.str());
}

void require(bool v,const std::string& msg) { if(!v) throw std::runtime_error(msg); }
int nib(char c) {
    if(c>='0'&&c<='9') return c-'0';
    if(c>='a'&&c<='f') return c-'a'+10;
    if(c>='A'&&c<='F') return c-'A'+10;
    throw std::runtime_error("invalid hex");
}
Bytes unhex(
    const std::string& s,
    size_t exact=0,
    size_t max_hex=2*1024*1024
) {
    require(s.size()%2==0 && (!exact||s.size()==2*exact) && s.size()<=max_hex,"invalid hex length");
    Bytes b(s.size()/2);
    for(size_t i=0;i<b.size();++i) b[i]=(nib(s[2*i])<<4)|nib(s[2*i+1]);
    return b;
}
template<class B> std::string hex(const B& b) {
    constexpr char a[]="0123456789abcdef";
    std::string s; s.reserve(b.size()*2);
    for(auto v:b){s+=a[v>>4];s+=a[v&15];}return s;
}
std::string hex32(uint32_t v) {
    std::ostringstream s;s<<std::hex<<std::setw(8)<<std::setfill('0')<<v;return s.str();
}
uint32_t parse32(const std::string& s) {
    auto b=unhex(s,4); uint32_t v=0;for(auto x:b)v=(v<<8)|x;return v;
}
void le32(uint8_t* b,uint32_t v){for(int i=0;i<4;++i)b[i]=uint8_t(v>>(8*i));}
Hash sha256d(const Bytes& b) {
    Hash a{}, h{};SHA256(b.data(),b.size(),a.data());SHA256(a.data(),a.size(),h.data());return h;
}
Hash tohash(const Bytes& v){ require(v.size()==32,"hash length"); Hash h{};std::copy(v.begin(),v.end(),h.begin());return h;}
Hash target_bytes(cpp_int x){
    require(x>=0,"negative target"); const cpp_int cap=(cpp_int(1)<<256)-1;
    if(x>cap)x=cap;
    Hash b{};for(auto& v:b){v=static_cast<uint8_t>((x&255).convert_to<unsigned>());x>>=8;}return b;
}
Hash share_target(double d){
    require(std::isfinite(d)&&d>=1.0,"invalid pool difficulty");
    return target_bytes(cpp_int(std::ldexp(1.0,256)/d));
}
Hash net_target(uint32_t b){
    unsigned e=b>>24,m=b&0x7fffff;
    require(m && !(b&0x800000) && e<=34,"invalid compact target");
    cpp_int t=m; if(e>3)t<<=8*(e-3);else t>>=8*(3-e);
    require(t>0&&t<(cpp_int(1)<<256),"compact target overflow");return target_bytes(t);
}
long double proof_difficulty(const Hash& hash)
{
    cpp_int value=0;

    // Kvanta5 compares RandomX hash bytes as a
    // little-endian unsigned 256-bit integer.

    for(int i=31;i>=0;--i) {
        value<<=8;
        value+=hash[i];
    }

    ++value;

    return std::ldexp(1.0L,256) /
        value.convert_to<long double>();
}

bool meets(const Hash& hash,const Hash& target){
    for(int i=31;i>=0;--i)if(hash[i]!=target[i])return hash[i]<target[i];
    return true;
}
Hash max_target(const Hash& a,const Hash& b){return meets(a,b)?b:a;}
void append(Bytes& a,const Bytes& b){a.insert(a.end(),b.begin(),b.end());}

// This chain uses custom Bech32m P2QR: 32-byte payload, NO witness version.
uint32_t polymod(const Bytes& v){
    uint32_t c=1; constexpr uint32_t g[]={0x3b6a57b2,0x26508e6d,0x1ea119fa,0x3d4233dd,0x2a1462b3};
    for(auto x:v){auto top=c>>25;c=((c&0x1ffffff)<<5)^x;for(int i=0;i<5;i++)if((top>>i)&1)c^=g[i];}return c;
}
Bytes payout_script(std::string a,const std::string& network){
    require(a.size()<=90&&!a.empty(),"invalid payout address length");
    const std::string hrp=network=="mainnet"?"kvqr":network=="testnet5"?"tnqr":"rxtqr";
    std::string lower=a;bool lo=false,up=false;
    for(auto& c:lower){if(c>='A'&&c<='Z'){up=true;c=char(c-'A'+'a');}else if(c>='a'&&c<='z')lo=true;}
    if(lower.rfind(hrp+"1",0)==0){
        require(!(lo&&up),"mixed-case P2QR address");
        constexpr char alpha[]="qpzry9x8gf2tvdw0s3jn54khce6mua7l";
        Bytes vals,check;
        for(char c:hrp)check.push_back(c>>5);
        check.push_back(0);for(char c:hrp)check.push_back(c&31);
        for(char c:lower.substr(hrp.size()+1)){const char* p=std::strchr(alpha,c);require(p&&*p,"invalid P2QR character");vals.push_back(p-alpha);}
        require(vals.size()==58,"invalid P2QR payload length");
        append(check,vals);require(polymod(check)==0x2bc830a3,"bad P2QR Bech32m checksum");
        vals.resize(vals.size()-6);
        Bytes prog;uint32_t acc=0;unsigned bits=0;
        for(auto v:vals){acc=(acc<<5)|v;bits+=5;if(bits>=8){bits-=8;prog.push_back(uint8_t(acc>>bits));}}
        require(prog.size()==32&&bits<5&&(acc&((1u<<bits)-1))==0,"invalid P2QR padding");
        Bytes out={0x50,0x20};append(out,prog);return out;
    }
    constexpr char base58[]="123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
    cpp_int n=0;for(char c:a){const char* p=std::strchr(base58,c);require(p&&*p,"invalid address or wrong network (expected "+hrp+"1...)");n=n*58+(p-base58);}
    Bytes rev;while(n){rev.push_back((n&255).convert_to<uint8_t>());n>>=8;}
    for(char c:a){if(c!='1')break;rev.push_back(0);}
    std::reverse(rev.begin(),rev.end());
    require(rev.size()==25&&rev[0]==(network=="mainnet"?5:196),"not a P2SH or P2QR address for selected network");
    Bytes body(rev.begin(),rev.begin()+21);Hash h=sha256d(body);
    require(std::equal(h.begin(),h.begin()+4,rev.begin()+21),"invalid P2SH checksum");
    Bytes out={0xa9,0x14};out.insert(out.end(),rev.begin()+1,rev.begin()+21);out.push_back(0x87);return out;
}
Bytes en2bytes(uint64_t n,size_t size){
    Bytes b(size);for(size_t i=0;i<size;++i){b[size-1-i]=uint8_t(n);n>>=8;}require(n==0,"extranonce2 exhausted");return b;
}
uint64_t compact(const Bytes& b,size_t& i){
    require(i<b.size(),"truncated transaction");uint8_t v=b[i++];if(v<253)return v;
    unsigned n=v==253?2:v==254?4:8;require(n<=b.size()-i,"truncated compactsize");
    uint64_t x=0;for(unsigned j=0;j<n;++j)x|=uint64_t(b[i++])<<(8*j);return x;
}
void skip(const Bytes& b,size_t& i,uint64_t n){require(n<=b.size()-i,"truncated coinbase");i+=size_t(n);}
bool coinbase_pays(const Bytes& cb,const Bytes& expected){
    size_t i=0;skip(cb,i,4);require(compact(cb,i)==1,"unexpected coinbase input count");
    skip(cb,i,36);auto script=compact(cb,i);skip(cb,i,script);skip(cb,i,4);
    auto outputs=compact(cb,i);require(outputs>0&&outputs<=10000,"invalid coinbase outputs");
    bool pays=false,other_positive=false;
    for(uint64_t j=0;j<outputs;++j){
        require(cb.size()-i>=8,"truncated output");uint64_t value=0;
        for(int k=0;k<8;++k)value|=uint64_t(cb[i++])<<(8*k);
        auto len=compact(cb,i);size_t start=i;skip(cb,i,len);
        if(value>0){if(len==expected.size()&&std::equal(expected.begin(),expected.end(),cb.begin()+start))pays=true;else other_positive=true;}
    }
    skip(cb,i,4);require(i==cb.size(),"unexpected coinbase format");return pays&&!other_positive;
}
// Block height from the start of the coinbase script (BIP34), or -1.
int64_t coinbase_height(const Bytes& cb){
    size_t i=0;skip(cb,i,4);compact(cb,i);skip(cb,i,36);
    auto script=compact(cb,i);
    if(script<1||i>=cb.size())return -1;
    unsigned n=cb[i++];
    if(n>=0x51&&n<=0x60)return n-0x50;
    if(n<1||n>4||script<1+uint64_t(n)||cb.size()-i<n)return -1;
    int64_t height=0;
    for(unsigned k=0;k<n;++k)height|=int64_t(cb[i++])<<(8*k);
    return height;
}
// Milliseconds on a clock that never goes backwards.
int64_t steady_ms(){
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        Clock::now().time_since_epoch()).count();
}
struct Job{
    std::string id;
    Hash seed{}, target{}, network_target{};
    Hash pool_target{};                    // the pool's own share difficulty
    std::atomic<int64_t> next_easy_block{0}; // see Engine::allow_submit
    Bytes prev, cb1, cb2, en1;
    std::vector<Hash> branches;
    uint32_t version=0,bits=0,ntime=0;
    size_t en2size=4;
    uint64_t generation=0;
    bool bench=false;
    bool solo=false;
    std::atomic<bool> claimed{false};

    int64_t height=-1;
    std::string previous_hash;
    std::vector<Bytes> transactions;

    double diff=0;

    Bytes coinbase(const Bytes& en2) const {
        Bytes cb=cb1;
        append(cb,en1);
        append(cb,en2);
        append(cb,cb2);
        return cb;
    }
    Header header(const Bytes& en2)const{
        Bytes cb=coinbase(en2);
        auto merkle=sha256d(cb);
        for(const auto& branch:branches){Bytes x(merkle.begin(),merkle.end());x.insert(x.end(),branch.begin(),branch.end());merkle=sha256d(x);}
        Header h{};le32(h.data(),version);
        std::copy(prev.begin(),prev.end(),h.begin()+4);
        std::copy(merkle.begin(),merkle.end(),h.begin()+36);
        le32(h.data()+68,ntime);le32(h.data()+72,bits);return h;
    }
};
std::shared_ptr<Job> parse_job(const json& p,const Bytes& en1,size_t en2size,double diff,const Bytes& spk,bool pool_payout=false){
    require(p.is_array()&&p.size()>=10,"not KV5X Stratum: missing RandomX seed");
    auto j=std::make_shared<Job>();j->id=p.at(0).get<std::string>();require(!j->id.empty()&&j->id.size()<=128,"job ID length");
    j->prev=unhex(p.at(1).get<std::string>(),32);
    for(size_t i=0;i<32;i+=4)std::reverse(j->prev.begin()+i,j->prev.begin()+i+4);
    j->cb1=unhex(p.at(2).get<std::string>());j->cb2=unhex(p.at(3).get<std::string>());
    require(p.at(4).is_array()&&p.at(4).size()<=64,"invalid merkle branches");
    for(auto& b:p.at(4))j->branches.push_back(tohash(unhex(b.get<std::string>(),32)));
    j->version=parse32(p.at(5).get<std::string>());j->bits=parse32(p.at(6).get<std::string>());
    j->ntime=parse32(p.at(7).get<std::string>());require(p.at(8).is_boolean(),"invalid clean jobs flag");
    j->seed=tohash(unhex(p.at(9).get<std::string>(),32));j->en1=en1;j->en2size=en2size;j->diff=diff;
    j->network_target=net_target(j->bits);j->pool_target=share_target(diff);
    j->target=max_target(j->pool_target,j->network_target);
    Bytes cb=j->cb1;append(cb,en1);append(cb,Bytes(en2size));append(cb,j->cb2);
    j->height=coinbase_height(cb);
    const bool pays_me=coinbase_pays(cb,spk); // also checks that the coinbase is well formed
    require(pays_me||pool_payout,"pool job does not pay your requested address; refusing to mine. "
        "If this is a PPLNS pool, start the miner again and choose PPLNS");
    return j;
}

struct Options{
    std::string ui_mode="static";
    bool ui_color=true;
    unsigned ui_refresh_ms=500;
    unsigned ui_events=12;
    std::string stats_file; // empty = off
    std::string numa="auto";
    bool affinity=true;
    unsigned memory_limit_mb=0;
    std::string mode="rpc";
    std::string address;
    std::string worker;
    std::string rpc_endpoint;
    std::string rpc_username;
    std::string rpc_password;

    unsigned rpc_timeout=30;
    unsigned poll_interval=1000;
    unsigned template_refresh=30;
    unsigned reconnect_interval=5;
    std::string pool,user,password="x",network="rxtestnet";
    bool pool_payout=false; // PPLNS: blocks pay the pool, and the pool pays this address
    unsigned threads=std::max(1u,std::thread::hardware_concurrency()/2),interval=10,bench=0;
    bool light=false,huge=true,selftest=false,selftest_full=false,no_pipeline=false;
};
#include "numa_resources.h"

struct Share {
    uint64_t generation;
    std::string id,en2;
    uint32_t time,nonce;
    bool block;

    Hash pow_hash{};
    Hash required_target{};
    int64_t height=-1;
};
class Engine{
    Options opts;std::mutex mu,qmu;std::condition_variable cv;
    std::shared_ptr<Job> desired,active;std::unique_ptr<Resources> res;
    std::thread manager;std::vector<std::thread> workers;
    bool quit=false,worker_stop=false;std::atomic<uint64_t> gen{0},extranonce{0};
    struct alignas(64) Counter{std::atomic<uint64_t> value{0};};
    std::unique_ptr<Counter[]> counters;
    std::deque<Share> shares;std::string failure;

    std::mutex best_mu;

    Hash best_all_hash{};
    Hash best_job_hash{};

    std::string best_job_id;

    bool have_best_all=false;
    bool have_best_job=false;

    long double best_all_value=0;
    long double best_job_value=0;

    void record_best(
        const Hash& hash,
        const std::string& job_id,
        uint64_t generation
    ) {
        std::lock_guard<std::mutex> lock(best_mu);

        if(gen.load(std::memory_order_relaxed)!=generation)
            return;

        if(best_job_id!=job_id) {
            best_job_id=job_id;
            have_best_job=false;
            best_job_value=0;
        }

        const bool all_record=
            !have_best_all ||
            meets(hash,best_all_hash);

        const bool job_record=
            !have_best_job ||
            meets(hash,best_job_hash);

        if(!all_record && !job_record)
            return;

        const auto difficulty=proof_difficulty(hash);

        if(all_record) {
            have_best_all=true;
            best_all_hash=hash;
            best_all_value=difficulty;

            dashboard.best_record(difficulty);
        }

        if(job_record) {
            have_best_job=true;
            best_job_hash=hash;
            best_job_value=difficulty;
        }
    }

    void work(unsigned index){
        bind_mining_cpu(
            res->worker_cpus.at(index),
            opts.affinity
        );
        uint64_t last=0;
        for(;;){
            std::shared_ptr<Job> j;
            {std::unique_lock<std::mutex> lk(mu);cv.wait(lk,[&]{return worker_stop||quit||(active&&active->generation!=last&&active->generation==gen.load());});
             if(worker_stop||quit)return;
             j=active;last=j->generation;}
            auto* vm=res->vm[index];

            Hash local_best{};
            bool have_local_best=false;


            auto current=[&]{
                return gen.load(std::memory_order_relaxed)==last
                    && !j->claimed.load(std::memory_order_acquire);
            };
            for(;;){
                if(!current())break;
                uint64_t e=extranonce.fetch_add(1);
                if(j->en2size<8&&e>=(uint64_t(1)<<(8*j->en2size))){fail("extranonce2 space exhausted");return;}
                Bytes en=en2bytes(e,j->en2size);std::string enhex=hex(en);
                Header h=j->header(en);Hash hash{};
                auto result=[&](uint32_t nonce){
                    counters[index].value.fetch_add(
                        1,std::memory_order_relaxed
                    );

                    if(!j->bench &&
                       (!have_local_best ||
                        meets(hash,local_best))) {

                        local_best=hash;
                        have_local_best=true;

                        record_best(hash,j->id,last);
                    }

                    if(!j->bench&&meets(hash,j->target)&&current()&&allow_submit(*j,hash)){
                        const bool block=meets(hash,j->network_target);
                        std::lock_guard<std::mutex> q(qmu);
                        if(current()){
                            if(shares.size()>=4096){queue_overflow=true;}
                            else {
                                Share s{
                                    last,j->id,enhex,j->ntime,nonce,block,
                                    hash,
                                    block?j->network_target:j->target,
                                    j->height
                                };

                                if(block)
                                    shares.push_front(std::move(s));
                                else
                                    shares.push_back(std::move(s));

                                if(j->solo)
                                    j->claimed.store(
                                        true,std::memory_order_release
                                    );
                            }
                        }
                    }

                };
                if(opts.no_pipeline){
                    for(uint64_t n=0;n<=UINT32_MAX&&current();++n){
                        le32(h.data()+76,uint32_t(n));randomx_calculate_hash(vm,h.data(),h.size(),hash.data());result(uint32_t(n));
                    }
                }else{
                    le32(h.data()+76,0);randomx_calculate_hash_first(vm,h.data(),h.size());
                    uint64_t n=1;
                    for(;n<=UINT32_MAX&&current();++n){
                        le32(h.data()+76,uint32_t(n));randomx_calculate_hash_next(vm,h.data(),h.size(),hash.data());result(uint32_t(n-1));
                    }
                    randomx_calculate_hash_last(vm,hash.data());result(uint32_t(n-1));
                }

            }
        }
    }
    void fail(const std::string& s){std::lock_guard<std::mutex> lk(mu);failure=s;gen.fetch_add(1);cv.notify_all();}
    void stop_workers(){
        {std::lock_guard<std::mutex> lk(mu);worker_stop=true;active.reset();cv.notify_all();}
        for(auto& t:workers)t.join();
        workers.clear();
        {std::lock_guard<std::mutex> lk(mu);worker_stop=false;}
    }
    void manage(){
        Hash seed{};bool prepared=false;uint64_t seen=0;
        try{
            for(;;){
                std::shared_ptr<Job> j;
                {std::unique_lock<std::mutex> lk(mu);cv.wait(lk,[&]{return quit||gen.load()!=seen;});if(quit)break;seen=gen.load();j=desired;}
                if(!j){std::lock_guard<std::mutex> lk(mu);active.reset();continue;}
                if(!prepared||seed!=j->seed){
                    ready=false;stop_workers();res.reset();res=std::make_unique<Resources>();
                    log("Preparing seed ",hex(j->seed).substr(0,16),"...");res->prepare(j->seed,opts);
                    seed=j->seed;prepared=true;
                    {std::lock_guard<std::mutex> lk(mu);if(quit)break;}
                    for(unsigned i=0;i<opts.threads;i++)workers.emplace_back([this,i]{try{work(i);}catch(const std::exception& e){fail(e.what());}});
                }
                {std::lock_guard<std::mutex> lk(mu);
                 if(!quit&&desired&&desired->seed==seed){active=desired;seen=gen.load();ready=true;}cv.notify_all();}
            }
        }catch(const std::exception& e){fail(e.what());}
        stop_workers();res.reset();
    }
public:
    // A hash can win a block and still be below the pool's share difficulty,
    // but only when the network is easier than the pool. Then almost every
    // hash qualifies, so send one per second instead of flooding the pool.
    static bool allow_submit(Job& j,const Hash& hash){
        if(j.solo||meets(hash,j.pool_target))return true;
        const auto now=steady_ms();
        auto next=j.next_easy_block.load(std::memory_order_relaxed);
        return now>=next&&
            j.next_easy_block.compare_exchange_strong(next,now+1000);
    }

    std::atomic<bool> ready{false},queue_overflow{false};

    std::pair<long double,long double> best_values()
    {
        std::string active_id;

        {
            std::lock_guard<std::mutex> lock(mu);

            if(desired)
                active_id=desired->id;
        }

        std::lock_guard<std::mutex> lock(best_mu);

        return {
            have_best_all?best_all_value:0,
            have_best_job && best_job_id==active_id
                ?best_job_value
                :0
        };
    }

    void telemetry()
    {
        auto best=best_values();

        dashboard.telemetry(
            hash_count(),
            best.first,
            best.second
        );
    }

    std::string best_text()
    {
        return ui_diff(best_values().first);
    }

    explicit Engine(Options o):opts(std::move(o)),counters(std::make_unique<Counter[]>(opts.threads)){manager=std::thread([this]{manage();});}
    uint64_t hash_count() const {uint64_t h=0;for(unsigned i=0;i<opts.threads;++i)h+=counters[i].value.load(std::memory_order_relaxed);return h;}
    ~Engine(){{std::lock_guard<std::mutex> lk(mu);quit=true;gen.fetch_add(1);cv.notify_all();}manager.join();}
    void publish(std::shared_ptr<Job> j){
        std::scoped_lock lk(mu,qmu);
        auto g=gen.fetch_add(1)+1;
        if(j)j->generation=g;
        shares.clear();desired=std::move(j);active.reset();cv.notify_all();
    }
    std::deque<Share> take(){std::lock_guard<std::mutex> q(qmu);std::deque<Share> out;out.swap(shares);return out;}
    uint64_t generation() const{return gen.load();}
    std::string error(){std::lock_guard<std::mutex> lk(mu);return failure;}
};

#include "network_transport.h"
#include "rpc_mining.h"

void request(Socket& s,uint64_t id,const std::string& m,json p){s.send_json({{"id",id},{"method",m},{"params",std::move(p)}});}
void session(const Options& o,Engine& engine,const Bytes& spk){
    Socket sock(o.pool);log("Connected to ",o.pool," as ",o.user);
    request(sock,1,"mining.subscribe",json::array({std::string("kv5x-cli/")+KV5X_VERSION}));
    Bytes en1;size_t en2size=0;double difficulty=0;bool subscribed=false,authorized=false,easy_warned=false;
    uint64_t nextid=100,ok=0,bad=0,blocks=0;std::map<uint64_t,Share> pending;
    auto started=Clock::now(),last=started,last_job=started,last_recv=started;uint64_t prev_hash=engine.hash_count();
    json held; // newest job, kept until the pool has sent everything needed to start it
    if(o.pool_payout)log("PPLNS: blocks pay the pool, and the pool pays you");
    while(!interrupted){
        engine.telemetry();
        dashboard.pending(pending.size());

        require(engine.error().empty(),engine.error());
        require(!engine.queue_overflow,"share queue overflow");
        std::string line;
        for(unsigned read_count=0;read_count<64&&sock.line(line,read_count?0:50);++read_count){
            last_recv=Clock::now();auto m=json::parse(line);require(m.is_object(),"invalid pool response");
            if(m.contains("method")&&m["method"].is_string()){
                const auto method=m["method"].get<std::string>();const auto& p=m.at("params");
                if(method=="mining.set_difficulty"){difficulty=p.at(0).get<double>();share_target(difficulty);}
                else if(method=="mining.set_extranonce"){
                    en1=unhex(p.at(0).get<std::string>());en2size=p.at(1).get<size_t>();require(!en1.empty()&&en1.size()<=32&&en2size>=4&&en2size<=8,"unsupported extranonce");engine.publish(nullptr);
                }else if(method=="mining.notify"){
                    held=p;
                }
            }else if(m.contains("id")&&m["id"].is_number_integer()){
                uint64_t id=m["id"].get<uint64_t>();bool success=m.contains("result")&&m["result"]==true;
                if(id==1){
                    const auto& r=m.at("result");require(r.is_array()&&r.size()>=3,"subscribe rejected");
                    en1=unhex(r.at(1).get<std::string>());en2size=r.at(2).get<size_t>();
                    require(!en1.empty()&&en1.size()<=32&&en2size>=4&&en2size<=8,"unsupported extranonce");
                    subscribed=true;request(sock,2,"mining.authorize",json::array({o.user,o.password}));
                }else if(id==2){require(success,"pool authorization rejected");authorized=true;log("Authorized");}
                else if(auto it=pending.find(id);it!=pending.end()){
                    const Share& proof=it->second;

                    const auto achieved=
                        proof_difficulty(proof.pow_hash);

                    const auto required=
                        proof_difficulty(proof.required_target);

                    dashboard.result(
                        success,
                        proof.block,
                        proof.block&&proof.height>=0
                            ?"#"+std::to_string(proof.height)
                            :proof.id,
                        achieved,
                        required,
                        true
                    );

                    if(success) {
                        ++ok;

                        if(proof.block) {
                            ++blocks;

                            log(
                                "BLOCK FOUND, accepted by pool",
                                " | achieved diff ",
                                ui_exact(achieved),
                                " | target diff ",
                                ui_exact(required)
                            );

                        } else {
                            log(
                                "Accepted share #",ok,
                                " | diff ",ui_exact(achieved)
                            );
                        }

                    } else {
                        ++bad;

                        log(
                            "Rejected share: ",
                            m.value("error",json(nullptr)).dump()
                        );
                    }
                    pending.erase(it);
                }
            }
            // Solo ckpool sends the first job before its login reply. In PPLNS mode it comes
            // even earlier, before the difficulty, so wait for both.
            if(!held.is_null()&&subscribed&&difficulty>=1&&(authorized||!o.pool_payout)){
                auto j=parse_job(held,en1,en2size,difficulty,spk,o.pool_payout);
                held=nullptr;
                require(o.network!="mainnet"||j->height<0||
                        j->height>=MAINNET_CHECKPOINT_HEIGHT,
                    "Pool is on the wrong chain: its job is for block "+
                    std::to_string(j->height)+", but the official chain is past "+
                    std::to_string(MAINNET_CHECKPOINT_HEIGHT));
                if(!easy_warned&&!meets(j->network_target,j->pool_target)){
                    easy_warned=true;
                    log("WARNING: network difficulty is below the pool's share "
                        "difficulty. The pool's node may be on the wrong chain.");
                }
                log("Job ",j->id," | diff ",j->diff," | bits ",hex32(j->bits),o.pool_payout?" | pool payout":" | payout verified");
                dashboard.job(
                    j->id,
                    j->height,
                    hex32(j->bits),
                    hex(j->seed),
                    proof_difficulty(j->network_target),
                    j->diff,
                    -1
                );

                engine.publish(j);
                last_job=Clock::now();
            }
        }
        // Submit current-generation results only; older job batches are discarded.
        for(auto& sh:engine.take()){
            if(sh.generation!=engine.generation())continue;
            require(pending.size()<4096,"too many unanswered submissions");
            uint64_t id=nextid++;
            request(sock,id,"mining.submit",json::array({o.user,sh.id,sh.en2,hex32(sh.time),hex32(sh.nonce)}));
            pending[id]=sh;
        }
        auto now=Clock::now();
        require(authorized||now-started<30s,"pool handshake timeout");
        require(now-last_job<5min&&now-last_recv<5min,"pool idle timeout");
        if(now-last>=std::chrono::seconds(o.interval)){
            auto h=engine.hash_count();double secs=std::chrono::duration<double>(now-last).count();
            std::ostringstream rate;rate<<std::fixed<<std::setprecision(1)<<(h-prev_hash)/secs;
            log(rate.str()," H/s | accepted ",ok," | rejected ",bad," | blocks found ",blocks," | pending ",pending.size(),
                " | best diff ",engine.best_text());
            prev_hash=h;last=now;
        }
    }
}
int benchmark(Options o){
    Engine e(o);auto j=std::make_shared<Job>();j->bench=true;j->id="bench";j->prev.resize(32);j->seed[0]=42;j->version=0x20000000;j->bits=0x207fffff;
    j->en2size=8;e.publish(j);
    while(!e.ready&&!interrupted){e.telemetry();require(e.error().empty(),e.error());std::this_thread::sleep_for(100ms);}
    if(interrupted)return 0;
    auto start=Clock::now();uint64_t beginning=e.hash_count();
    while(!interrupted&&Clock::now()-start<std::chrono::seconds(o.bench)){e.telemetry();require(e.error().empty(),e.error());std::this_thread::sleep_for(100ms);}
    auto end=Clock::now();auto h=e.hash_count()-beginning;
    e.publish(nullptr);log("Benchmark: ",h," hashes / ",std::chrono::duration<double>(end-start).count()," s = ",h/std::chrono::duration<double>(end-start).count()," H/s");return 0;
}
void selftest(Options o){
    require(hex(sha256d(Bytes{}))=="5df6e0e2761359d30a8275058e299fcc0381534545f55cf43e41983f5d4c9456","SHA256d vector");
    require(hex(share_target(256))==std::string(62,'0')+"01","difficulty vector");
    auto spk=payout_script("2N8HtCkeKLdUwbwekA2QrcLzoCv4wc1QMkL","rxtestnet");
    require(spk.size()==23,"base58 output");
    Hash seed{};seed[0]=42;o.light=!o.selftest_full;if(o.light)o.threads=1;Resources r;r.prepare(seed,o);
    Header a{},b{};a[0]=1;b[0]=2;Hash expected{},actual{},expected2{};
    randomx_calculate_hash(r.vm[0],a.data(),a.size(),expected.data());
    randomx_calculate_hash(r.vm[0],b.data(),b.size(),expected2.data());
    randomx_calculate_hash_first(r.vm[0],a.data(),a.size());
    randomx_calculate_hash_next(r.vm[0],b.data(),b.size(),actual.data());require(expected==actual,"pipelined hash mismatch (first)");
    randomx_calculate_hash_last(r.vm[0],actual.data());require(expected2==actual,"pipelined hash mismatch (last)");
    ReferenceVM reference(seed.data(),seed.size());

    require(
        expected==reference.hash(a.data(),a.size()),
        "RandomX reference hash mismatch"
    );
    const std::string qr="rxtqr1qqqsyqcyq5rqwzqfpg9scrgwpugpzysnzs23v9ccrydpk8qarc0s650pvs";
    auto qrspk=payout_script(qr,"rxtestnet");
    require(hex(qrspk)=="5020000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f","P2QR script mismatch");
    auto reject=[&](auto&& fn){bool rejected=false;try{fn();}catch(const std::exception&){rejected=true;}require(rejected,"unsafe input accepted");};
    reject([&]{payout_script(qr.substr(0,qr.size()-1)+"q","rxtestnet");});
    reject([&]{payout_script(qr,"mainnet");});
    json notify=json::array({"fixture","03020100070605040b0a09080f0e0d0c13121110171615141b1a19181f1e1d1c",
        "02000000010000000000000000000000000000000000000000000000000000000000000000ffffffff0b010208",
        "ffffffff0100f2052a01000000225020000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f00000000",
        json::array(),"20000000","207fffff","68500000",true,hex(seed)});
    auto j=parse_job(notify,unhex("12345678"),4,256,qrspk);
    auto hdr=j->header(unhex("00000009"));
    require(hex(hdr)=="00000020000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1fd8e9dc1c92e1f5d4f2713832fd063f2ba671d69eafd54dfa00c6dee88b4129ed00005068ffff7f2000000000","Stratum header mismatch");
    randomx_calculate_hash(r.vm[0],hdr.data(),hdr.size(),actual.data());
    require(
        actual==reference.hash(hdr.data(),hdr.size()),
        "Reference pool job hash mismatch"
    );
    reject([&]{parse_job(notify,unhex("12345678"),4,256,spk);});
    require(parse_job(notify,unhex("12345678"),4,256,spk,true)!=nullptr,"pool mode refused a valid job");
    {auto broken=notify;broken[3]="ffffffff01";reject([&]{parse_job(broken,unhex("12345678"),4,256,spk,true);});}
    require(j->target==j->network_target,"network block target must not be missed");
    require(j->height==2,"coinbase height mismatch"); // script starts 01 02

    // Easy network, hard pool: one low share now, then wait a second.
    Hash low{};low.fill(0x11);
    require(meets(low,j->network_target)&&!meets(low,j->pool_target),"flood guard fixture");
    require(Engine::allow_submit(*j,low)&&!Engine::allow_submit(*j,low),"flood guard failed");
    require(Engine::allow_submit(*j,Hash{}),"flood guard blocked a real share");
    for(const char* bad:{"","IP:PORT","POOL_HOST:PORT","pool.example.com","host:0","host:70000","host:12x"})
        reject([&]{split_endpoint(bad);});
    require(split_endpoint("stratum+tcp://pool.example:3333").second=="3333","endpoint parsing");
    rpc_selftest(qrspk);

    log(
        "Self-test passed: payout scripts, Stratum header, "
        "RandomX reference hashes, pipeline and RPC block construction."
    );
}

int main(int argc,char** argv)
{
    std::signal(SIGINT,signal_stop);
    std::signal(SIGTERM,signal_stop);

#ifdef SIGPIPE
    std::signal(SIGPIPE,SIG_IGN);
#endif

    std::string config_path="kv5x.config";
    std::string stats_file;

    if(argc==2 && std::string(argv[1])=="--version") {
        std::cout<<"kv5x-cli "<<KV5X_VERSION<<std::endl;
        return 0;
    }

    if(argc==2 && (std::string(argv[1])=="--help" ||
                   std::string(argv[1])=="-h")) {
        std::cout<<
            "kv5x-cli "<<KV5X_VERSION<<" - Kvanta5 (KV5) RandomX v2 CPU miner\n\n"
            "  kv5x-cli                 mine using ./kv5x.config\n"
            "  kv5x-cli --solo          mine on the solo pool, without asking\n"
            "  kv5x-cli --pplns         mine on the PPLNS pool, without asking\n"
            "  kv5x-cli --config FILE   mine using another config file\n"
            "  kv5x-cli --stats-file FILE\n"
            "                           save live numbers there for the web page, even if\n"
            "                           the config has stats_file turned off\n"
            "  kv5x-cli --self-test     check that hashing works on this computer\n"
            "  kv5x-cli --version       show the version\n\n"
            "See README.md for setup."<<std::endl;
        return 0;
    }

    try {
        if(argc==2 &&
           (std::string(argv[1])=="--self-test" ||
            std::string(argv[1])=="--self-test-full")) {

            Options options;
            options.threads=1;
            options.selftest_full=
                std::string(argv[1])=="--self-test-full";

            verify_consensus_hashes();
            selftest(options);
            return 0;
        }

        std::string choice;
        bool pick=false; // for start.sh: only settle the mode and print it

        for(int i=1;i<argc;i+=2) {
            const std::string option=argv[i];

            if(option=="--solo" || option=="--pplns" || option=="--pick") {
                if(option=="--pick")pick=true;
                else choice=option.substr(2);
                --i; // no value after these
                continue;
            }

            require(
                option=="--config" || option=="--stats-file",
                "Unknown option "+option+". Run kv5x-cli --help"
            );
            require(i+1<argc,option+" needs a file name");

            (option=="--config"?config_path:stats_file)=argv[i+1];
        }

        // Ctrl+C has to work while the miner waits for an answer.
        std::signal(SIGINT,SIG_DFL);
        Options o=load_config(config_path,choice);
        std::signal(SIGINT,signal_stop);

        if(pick) {
            std::cout<<o.mode<<std::endl;
            return 0;
        }

        // A name in the config wins, so the page and miner agree on it.
        if(o.stats_file.empty())
            o.stats_file=stats_file;

        DashboardScope dashboard_scope;

        dashboard.start(
            o.ui_mode,
            o.ui_color,
            o.ui_refresh_ms,
            o.ui_events,
            o.interval,
            o.mode,
            o.network,
            o.worker,
            o.address,
            o.mode=="rpc"?o.rpc_endpoint:
                !o.pool.empty()?o.pool:"offline",
            o.threads,
            o.light,
            o.numa,
            o.affinity,
            o.stats_file
        );

        log("KV5X-CLI ",KV5X_VERSION," | Kvanta5 RandomX v2");
        log("Network: ",o.network);
        log("Mode: ",o.mode);
        log("Threads: ",o.threads);
        log("Developer fee: 0%");

        verify_consensus_hashes();

        if(o.bench)
            return benchmark(o);

        auto spk=payout_script(o.address,o.network);

        log("Payout address: ",o.address);
        log("Payout script: ",hex(spk));

        Engine engine(o);

        while(!interrupted) {
            try {
                if(o.mode=="rpc")
                    rpc_session(o,engine,spk);
                else
                    session(o,engine,spk);
            } catch(const std::exception& e) {
                if(!interrupted)
                    log("Session ended: ",e.what());
            }

            engine.publish(nullptr);

            require(engine.error().empty(),engine.error());
            require(!engine.queue_overflow,"Share queue overflow");

            if(!interrupted) {
                log("Retrying in ",o.reconnect_interval," seconds");

                for(unsigned i=0;
                    i<o.reconnect_interval*10 && !interrupted;
                    ++i) {
                    std::this_thread::sleep_for(100ms);
                }
            }
        }

        return 0;

    } catch(const std::exception& e) {
        std::cerr<<"Error: "<<e.what()<<std::endl;
        return 1;
    }
}
