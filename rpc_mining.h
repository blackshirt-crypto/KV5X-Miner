
#pragma once

unsigned config_uint(
    const json& object,
    const std::string& key,
    unsigned fallback,
    unsigned maximum
) {
    if(!object.contains(key))
        return fallback;

    require(
        object.at(key).is_number_integer(),
        "Invalid configuration field: "+key
    );

    auto value=object.at(key).get<int64_t>();

    require(
        value>0 &&
        value<=static_cast<int64_t>(maximum),
        "Configuration value out of range: "+key
    );

    return static_cast<unsigned>(value);
}

// Runs a config check and puts the setting name in front of any error.
template<class F>
void check_setting(const std::string& name,F&& check)
{
    try {
        check();
    } catch(const std::exception& e) {
        throw std::runtime_error(name+": "+e.what());
    }
}

// "solo", "pplns" or "rpc". The old name "stratum" means solo.
std::string plain_mode(const std::string& mode)
{
    return mode=="stratum"?"solo":mode;
}

// The settings of one pool. Older configs call the solo pool "stratum".
const json& pool_section(const json& c,const std::string& mode)
{
    if(c.contains(mode))
        return c.at(mode);

    if(mode=="solo" && c.contains("stratum"))
        return c.at("stratum");

    throw std::runtime_error(
        "There is no \""+mode+"\" pool in your config. "
        "Copy that part from kv5x.config.example"
    );
}

// Prints to stderr, so start.sh can read the answer from stdout.
std::string ask_mode(const std::string& solo,const std::string& pplns)
{
#ifndef _WIN32
    require(
        isatty(STDIN_FILENO),
        "Nobody is here to choose solo or PPLNS. Use --solo or --pplns, "
        "or set \"mode\" to \"solo\" or \"pplns\" in the config"
    );
#endif
    const auto width=static_cast<int>(std::max(solo.size(),pplns.size())+3);

    std::cerr<<"\n How do you want to mine KV5?\n\n"<<std::left
        <<"   1) Solo    "<<std::setw(width)<<solo
        <<"Find a block and the whole reward is yours\n"
        <<"   2) PPLNS   "<<std::setw(width)<<pplns
        <<"Share every block, for smaller but steadier pay\n\n";

    for(;;) {
        std::cerr<<" Type 1 or 2, then press Enter: "<<std::flush;
        std::string answer;

        require(bool(std::getline(std::cin,answer)),"No choice was made");

        answer.erase(
            std::remove_if(answer.begin(),answer.end(),[](unsigned char x){
                return std::isspace(x);
            }),
            answer.end()
        );
        std::transform(answer.begin(),answer.end(),answer.begin(),
            [](unsigned char x){return char(std::tolower(x));});

        if(answer=="1" || answer=="solo")return "solo";
        if(answer=="2" || answer=="pplns")return "pplns";
    }
}

// choice: "" = whatever the config says, or "solo", "pplns"
Options parse_config(const std::string& path,const std::string& choice="")
{
    std::ifstream file(path);

    require(
        file.is_open(),
        "Cannot open "+path+". Copy kv5x.config.example to kv5x.config and edit it"
    );

    json c;

    try {
        file>>c;
    } catch(const json::parse_error& e) {
        // Turn the byte position into a line number.
        file.clear();
        file.seekg(0);
        std::string text{
            std::istreambuf_iterator<char>(file),
            std::istreambuf_iterator<char>()
        };
        auto end=text.begin()+std::min(e.byte,text.size());

        throw std::runtime_error(
            path+" has a typo on or just before line "+
            std::to_string(1+std::count(text.begin(),end,'\n'))+
            " (often a missing comma or quote)"
        );
    }

    require(c.is_object(),"Invalid configuration");

    Options o;

    o.mode=plain_mode(
        choice.empty()?c.at("mode").get<std::string>():choice
    );
    o.network=c.at("network").get<std::string>();

    require(
        o.mode=="ask" ||
        o.mode=="solo" ||
        o.mode=="pplns" ||
        o.mode=="rpc" ||
        o.mode=="benchmark",
        "Mode must be ask, solo, pplns, rpc or benchmark"
    );

    require(
        o.network=="testnet5" ||
        o.network=="mainnet",
        "Network must be testnet5 or mainnet"
    );

    if(!c.contains("threads") ||
       (c.at("threads").is_string() &&
        c.at("threads").get<std::string>()=="auto")) {

        o.threads=automatic_threads();

    } else {
        o.threads=config_uint(
            c,"threads",o.threads,4096
        );
    }

    o.interval=config_uint(
        c,"report_interval",10,3600
    );

    o.reconnect_interval=config_uint(
        c,"reconnect_interval",5,3600
    );

    auto rx=c.value("randomx",json::object());

    o.light=rx.value("light_mode",false);
    o.huge=rx.value("huge_pages",true);
    o.no_pipeline=!rx.value("pipeline",true);

    o.numa=rx.value("numa",std::string("auto"));
    o.affinity=rx.value("affinity",true);

    require(
        o.numa=="auto" ||
        o.numa=="node" ||
        o.numa=="socket" ||
        o.numa=="single",
        "Invalid RandomX NUMA configuration"
    );

    if(rx.contains("memory_limit_mb")) {
        auto limit=rx.at("memory_limit_mb").get<int64_t>();

        require(
            limit>=0 && limit<=1048576,
            "Invalid RandomX memory limit"
        );

        o.memory_limit_mb=static_cast<unsigned>(limit);
    }

    o.stats_file=c.value("stats_file",std::string{});

    if(c.contains("ui")) {
        const auto& ui=c.at("ui");

        o.ui_mode=ui.value(
            "mode",std::string("static")
        );

        o.ui_color=ui.value("color",true);

        o.ui_refresh_ms=config_uint(
            ui,"refresh_ms",500,10000
        );

        require(
            o.ui_refresh_ms>=100,
            "UI refresh interval must be at least 100ms"
        );

        o.ui_events=config_uint(
            ui,"recent_events",12,40
        );

        require(
            o.ui_mode=="static" ||
            o.ui_mode=="plain",
            "UI mode must be static or plain"
        );
    }

    if(o.mode=="benchmark") {
        o.bench=config_uint(
            c,"benchmark_seconds",60,86400
        );
        return o;
    }

    o.address=c.at("address").get<std::string>();
    o.worker=c.value("worker",std::string{});

    require(
        !o.address.empty() && o.address!="YourAddressHere",
        "Put your KV5 address in the \"address\" setting"
    );

    check_setting("address",[&]{
        payout_script(o.address,o.network);
    });

    require(
        o.worker.size()<=32 &&
        o.worker.find_first_not_of(
            "abcdefghijklmnopqrstuvwxyz"
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            "0123456789_-"
        )==std::string::npos,
        "Invalid worker name"
    );

    if(o.mode=="ask") {
        // Both pools have to be right before asking.
        const auto solo=parse_config(path,"solo");
        const auto pplns=parse_config(path,"pplns");

        return ask_mode(solo.pool,pplns.pool)=="solo"?solo:pplns;
    }

    if(o.mode=="solo" || o.mode=="pplns") {
        const auto& s=pool_section(c,o.mode);

        o.pool=s.at("endpoint").get<std::string>();
        o.password=s.value("password",std::string("x"));
        o.pool_payout=o.mode=="pplns";

        check_setting(o.mode+" endpoint",[&]{split_endpoint(o.pool);});

        o.user=o.address;

        if(!o.worker.empty())
            o.user+="."+o.worker;

    } else {
        const auto& r=c.at("rpc");

        o.rpc_endpoint=r.at("endpoint").get<std::string>();
        o.rpc_username=r.at("username").get<std::string>();
        o.rpc_password=r.at("password").get<std::string>();

        check_setting("rpc endpoint",[&]{split_endpoint(o.rpc_endpoint);});

        require(
            !o.rpc_username.empty() &&
            !o.rpc_password.empty(),
            "RPC endpoint and credentials required"
        );

        require(
            o.rpc_username.find(':')==std::string::npos,
            "RPC username cannot contain a colon"
        );

        o.rpc_timeout=config_uint(
            r,"timeout_seconds",30,3600
        );

        o.poll_interval=config_uint(
            r,"poll_interval_ms",1000,60000
        );

        o.template_refresh=config_uint(
            r,"template_refresh_seconds",30,3600
        );
    }

    return o;
}

Options load_config(const std::string& path,const std::string& choice="")
{
    try {
        return parse_config(path,choice);
    } catch(const json::exception& e) {
        // Missing setting, or text where a number belongs.
        throw std::runtime_error(path+": "+e.what());
    }
}

struct ReferenceVM {
    std::unique_ptr<
        randomx_cache,
        decltype(&randomx_release_cache)
    > cache{
        randomx_alloc_cache(RANDOMX_FLAG_DEFAULT),
        randomx_release_cache
    };

    std::unique_ptr<
        randomx_vm,
        decltype(&randomx_destroy_vm)
    > vm{nullptr,randomx_destroy_vm};

    ReferenceVM(const void* key,size_t key_size) {
        require(
            cache.get()!=nullptr,
            "Reference cache allocation failed"
        );

        randomx_init_cache(
            cache.get(),key,key_size
        );

        vm.reset(
            randomx_create_vm(
                RANDOMX_FLAG_V2,
                cache.get(),
                nullptr
            )
        );

        require(
            vm.get()!=nullptr,
            "Reference VM allocation failed"
        );
    }

    Hash hash(const void* data,size_t size) {
        Hash h{};

        randomx_calculate_hash(
            vm.get(),data,size,h.data()
        );

        return h;
    }
};

void verify_consensus_hashes()
{
    const std::string key="test key 000";

    ReferenceVM reference(
        key.data(),key.size()
    );

    const std::string a="This is a test";
    const std::string b="Lorem ipsum dolor sit amet";

    require(
        hex(reference.hash(a.data(),a.size()))==
        "ff94ab4633ba71cf4fb650a54d63b1beaa7f18d52cb315ae526a555e4a6ac533",
        "Kvanta5 RandomX v2 consensus vector 1 failed"
    );

    require(
        hex(reference.hash(b.data(),b.size()))==
        "6a7156430f85b42134c9e4b4a270fadc63fcb1189da5bb4a33d7a7d385b2c3dc",
        "Kvanta5 RandomX v2 consensus vector 2 failed"
    );

    log("Kvanta5 RandomX v2 known-answer vectors verified");
}

void put_le32(Bytes& data,uint32_t value)
{
    for(unsigned i=0;i<4;++i)
        data.push_back(uint8_t(value>>(8*i)));
}

void put_le64(Bytes& data,uint64_t value)
{
    for(unsigned i=0;i<8;++i)
        data.push_back(uint8_t(value>>(8*i)));
}

void put_compact(Bytes& data,uint64_t value)
{
    if(value<253) {
        data.push_back(uint8_t(value));
    } else if(value<=65535) {
        data.push_back(253);
        data.push_back(uint8_t(value));
        data.push_back(uint8_t(value>>8));
    } else if(value<=UINT32_MAX) {
        data.push_back(254);
        put_le32(data,uint32_t(value));
    } else {
        data.push_back(255);
        put_le64(data,value);
    }
}

Bytes height_script(int64_t height)
{
    require(
        height>0 && height<=INT32_MAX,
        "Invalid block height"
    );

    if(height<=16)
        return Bytes{uint8_t(0x50+height)};

    Bytes number;

    while(height) {
        number.push_back(uint8_t(height&255));
        height>>=8;
    }

    if(number.back()&0x80)
        number.push_back(0);

    Bytes script{uint8_t(number.size())};

    append(script,number);

    return script;
}

Hash merkle_pair(
    const Hash& left,
    const Hash& right
) {
    Bytes data(left.begin(),left.end());

    data.insert(
        data.end(),right.begin(),right.end()
    );

    return sha256d(data);
}

std::vector<Hash> coinbase_branches(
    std::vector<Hash> hashes
) {
    require(!hashes.empty(),"Missing coinbase placeholder");

    std::vector<Hash> branches;

    while(hashes.size()>1) {
        branches.push_back(hashes[1]);

        if(hashes.size()%2)
            hashes.push_back(hashes.back());

        std::vector<Hash> next;

        next.reserve(hashes.size()/2);

        for(size_t i=0;i<hashes.size();i+=2) {
            next.push_back(
                merkle_pair(hashes[i],hashes[i+1])
            );
        }

        hashes=std::move(next);
    }

    return branches;
}

Hash decode_display_hash(const std::string& text)
{
    auto raw=unhex(text,32);

    std::reverse(raw.begin(),raw.end());

    return tohash(raw);
}

std::shared_ptr<Job> parse_rpc_template(
    const json& t,
    const Bytes& spk
) {
    require(t.is_object(),"Invalid block template");

    require(
        t.contains("powalgo") &&
        t.at("powalgo").is_string(),
        "Daemon does not advertise a PoW algorithm"
    );

    require(
        t.at("powalgo").get<std::string>()==
            "kvanta5-randomx-v2",
        "Node is not offering RandomX work yet. Is it version 1.0.4 and fully synced?"
    );

    require(
        t.contains("seedhash"),
        "RandomX block template lacks seedhash"
    );

    if(t.contains("default_witness_commitment")) {
        const auto& witness=t.at(
            "default_witness_commitment"
        );

        require(
            witness.is_null() ||
            (witness.is_string() &&
             witness.get<std::string>().empty()),
            "SegWit commitment is not supported"
        );
    }

    auto j=std::make_shared<Job>();

    j->solo=true;
    j->height=t.at("height").get<int64_t>();

    j->previous_hash=
        t.at("previousblockhash").get<std::string>();

    auto previous=decode_display_hash(j->previous_hash);

    j->prev.assign(
        previous.begin(),previous.end()
    );

    j->id=j->previous_hash;

    // seedhash is the raw 32-byte RandomX key.
    // It must NOT be byte-reversed.

    j->seed=tohash(
        unhex(t.at("seedhash").get<std::string>(),32)
    );

    auto version=t.at("version").get<int64_t>();
    auto timestamp=t.at("curtime").get<int64_t>();

    require(
        version>=INT32_MIN &&
        version<=static_cast<int64_t>(UINT32_MAX),
        "Invalid block version"
    );

    require(
        timestamp>0 && timestamp<=UINT32_MAX,
        "Invalid block timestamp"
    );

    if(t.contains("mintime")) {
        require(
            timestamp>=t.at("mintime").get<int64_t>(),
            "Template timestamp below minimum"
        );
    }

    j->version=static_cast<uint32_t>(version);
    j->ntime=static_cast<uint32_t>(timestamp);

    j->bits=parse32(
        t.at("bits").get<std::string>()
    );

    j->network_target=net_target(j->bits);
    j->target=j->network_target;

    if(t.contains("target")) {
        require(
            decode_display_hash(
                t.at("target").get<std::string>()
            )==j->network_target,
            "Template target does not match nBits"
        );
    }

    require(
        t.value(
            "noncerange",
            std::string("00000000ffffffff")
        )=="00000000ffffffff",
        "Unsupported nonce range"
    );

    j->en2size=8;

    // Non-witness coinbase.

    Bytes script=height_script(j->height);

    if(t.contains("coinbaseaux")) {
        const auto& aux=t.at("coinbaseaux");

        require(
            aux.is_object(),
            "Invalid coinbase auxiliary data"
        );

        for(auto it=aux.begin();it!=aux.end();++it) {
            append(
                script,
                unhex(it.value().get<std::string>())
            );
        }
    }

    // Push 16 bytes: random 8-byte instance prefix
    // followed by the miner's 8-byte extranonce.

    script.push_back(16);

    j->en1.resize(8);

    require(
        RAND_bytes(
            j->en1.data(),
            static_cast<int>(j->en1.size())
        )==1,
        "Extranonce generation failed"
    );

    require(
        script.size()+16<=100,
        "Coinbase scriptSig exceeds 100 bytes"
    );

    // Transaction version.

    put_le32(j->cb1,2);

    // Exactly one coinbase input.

    put_compact(j->cb1,1);

    j->cb1.insert(j->cb1.end(),32,0);
    put_le32(j->cb1,UINT32_MAX);

    put_compact(
        j->cb1,
        script.size()+16
    );

    append(j->cb1,script);

    // The existing Job interface inserts en1 / en2 here.
    // Everything afterwards goes into cb2.

    put_le32(j->cb2,UINT32_MAX);

    // Exactly one payout output.

    auto value=t.at("coinbasevalue").get<int64_t>();

    require(
        value>0,
        "Invalid coinbase reward"
    );

    put_compact(j->cb2,1);
    put_le64(j->cb2,static_cast<uint64_t>(value));
    put_compact(j->cb2,spk.size());
    append(j->cb2,spk);

    // Locktime.

    put_le32(j->cb2,0);

    require(
        coinbase_pays(
            j->coinbase(Bytes(8)),spk
        ),
        "Constructed coinbase payout verification failed"
    );

    std::vector<Hash> txids;

    // Placeholder for the locally constructed coinbase.

    txids.push_back(Hash{});

    const auto& transactions=t.at("transactions");

    require(
        transactions.is_array(),
        "Invalid template transaction list"
    );

    for(const auto& tx:transactions) {
        auto data=unhex(
            tx.at("data").get<std::string>(),
            0,
            256ULL*1024*1024
        );

        auto id=decode_display_hash(
            tx.at("txid").get<std::string>()
        );

        require(
            sha256d(data)==id,
            "Transaction data does not match txid; "
            "witness transactions are not supported"
        );

        if(tx.contains("hash")) {
            require(
                decode_display_hash(
                    tx.at("hash").get<std::string>()
                )==id,
                "Witness transaction rejected"
            );
        }

        txids.push_back(id);

        j->transactions.push_back(
            std::move(data)
        );
    }

    j->branches=coinbase_branches(
        std::move(txids)
    );

    return j;
}

Bytes serialize_rpc_block(
    const Job& job,
    const Share& share
) {
    auto en2=unhex(share.en2,job.en2size);

    auto header=job.header(en2);

    le32(header.data()+76,share.nonce);

    Bytes block(header.begin(),header.end());

    put_compact(
        block,
        1+job.transactions.size()
    );

    append(
        block,
        job.coinbase(en2)
    );

    for(const auto& tx:job.transactions)
        append(block,tx);

    return block;
}

std::string base64_encode(const std::string& input)
{
    require(input.size()<8192,"RPC credentials too long");

    std::string output(
        4*((input.size()+2)/3)+1,'\0'
    );

    int size=EVP_EncodeBlock(
        reinterpret_cast<unsigned char*>(output.data()),
        reinterpret_cast<const unsigned char*>(input.data()),
        static_cast<int>(input.size())
    );

    require(size>=0,"Base64 encoding failed");

    output.resize(static_cast<size_t>(size));

    return output;
}

struct RpcError : public std::runtime_error {
    int code;

    RpcError(int c,const std::string& message)
        :std::runtime_error(message),code(c) {}
};

class RpcClient {
    const Options& options;

    std::string endpoint;
    std::string authorization;

    bool legacy_rule_required=false;

public:
    explicit RpcClient(const Options& o)
        :options(o),
         endpoint(o.rpc_endpoint),
         authorization(
             base64_encode(
                 o.rpc_username+":"+o.rpc_password
             )
         )
    {
        if(endpoint.rfind("http://",0)==0)
            endpoint.erase(0,7);

        require(
            endpoint.find_first_of("\r\n/")==std::string::npos,
            "RPC endpoint must be HOST:PORT"
        );
    }

    json call(
        const std::string& method,
        json params=json::array()
    ) {
        Socket connection(endpoint);

        auto payload=json{
            {"jsonrpc","1.0"},
            {"id",1},
            {"method",method},
            {"params",std::move(params)}
        }.dump();

        std::ostringstream request;

        request
            <<"POST / HTTP/1.0\r\n"
            <<"Host: "<<endpoint<<"\r\n"
            <<"Authorization: Basic "<<authorization<<"\r\n"
            <<"Content-Type: application/json\r\n"
            <<"Content-Length: "<<payload.size()<<"\r\n"
            <<"Connection: close\r\n\r\n"
            <<payload;

        auto response=json::parse(
            connection.http(
                request.str(),
                options.rpc_timeout
            )
        );

        require(
            response.is_object(),
            "Invalid JSON-RPC response"
        );

        if(response.contains("error") &&
           !response.at("error").is_null()) {

            const auto& error=response.at("error");

            if(error.is_object()) {
                throw RpcError(
                    error.value("code",-1),
                    error.value(
                        "message",
                        std::string("RPC error")
                    )
                );
            }

            throw RpcError(-1,"RPC request failed");
        }

        require(
            response.contains("result"),
            "JSON-RPC result missing"
        );

        return response.at("result");
    }

    json block_template()
    {
        // Normally no SegWit rule is requested.
        // Some Bitcoin-derived RPC implementations require
        // the capability acknowledgment even when inactive.
        // The parser still rejects actual witness data.

        auto fetch=[&](bool acknowledge_legacy_rule) {
            json rules=json::array();

            if(acknowledge_legacy_rule)
                rules.push_back("segwit");

            return call(
                "getblocktemplate",
                json::array({
                    json{{"rules",rules}}
                })
            );
        };

        if(legacy_rule_required)
            return fetch(true);

        try {
            return fetch(false);

        } catch(const RpcError& e) {
            if(e.code==-8 &&
               std::string(e.what()).find("segwit rule")!=
                    std::string::npos) {

                legacy_rule_required=true;

                return fetch(true);
            }

            throw;
        }
    }
};

// Stops mining on a node that is not on the official mainnet chain.
void check_mainnet_chain(RpcClient& rpc)
{
    std::string hash;

    try {
        hash=rpc.call(
            "getblockhash",
            json::array({MAINNET_CHECKPOINT_HEIGHT})
        ).get<std::string>();

    } catch(const RpcError& e) {
        require(
            e.code!=-8, // block height out of range
            "Node has not reached block "+
            std::to_string(MAINNET_CHECKPOINT_HEIGHT)+
            ". It is still syncing or on the wrong chain"
        );

        log("Chain check skipped: ",e.what());
        return;

    } catch(const std::exception&) {
        // Usually an rpcwhitelist that leaves out getblockhash.
        log("Chain check skipped: add getblockhash to this user's rpcwhitelist");
        return;
    }

    require(
        hash==MAINNET_CHECKPOINT_HASH,
        "Node is on the wrong chain: block "+
        std::to_string(MAINNET_CHECKPOINT_HEIGHT)+
        " is not the official one"
    );

    log("Official chain verified");
}

void rpc_session(
    const Options& o,
    Engine& engine,
    const Bytes& spk
) {
    RpcClient rpc(o);

    auto validation=rpc.call(
        "validateaddress",
        json::array({o.address})
    );

    require(
        validation.value("isvalid",false),
        "Daemon rejected payout address"
    );

    require(
        unhex(
            validation.at("scriptPubKey").get<std::string>()
        )==spk,
        "Daemon payout script differs from local payout script"
    );

    log("RPC payout address verified");

    if(o.network=="mainnet")
        check_mainnet_chain(rpc);

    std::shared_ptr<Job> job;

    uint64_t accepted=0;
    uint64_t rejected=0;

    auto next_poll=Clock::now();
    auto refresh=Clock::now();
    auto last_report=Clock::now();

    uint64_t previous_hashes=engine.hash_count();

    while(!interrupted) {
        engine.telemetry();

        require(engine.error().empty(),engine.error());

        require(
            !engine.queue_overflow,
            "RPC candidate queue overflow"
        );

        for(auto& share:engine.take()) {
            if(!job ||
               share.generation!=engine.generation() ||
               !share.block)
                continue;

            auto block=serialize_rpc_block(
                *job,share
            );

            int64_t height=job->height;

            const auto achieved=
                proof_difficulty(share.pow_hash);

            const auto required=
                proof_difficulty(share.required_target);

            dashboard.phase("Submitting block");
            engine.telemetry();

            // No additional hashing while submitting.

            engine.publish(nullptr);
            job.reset();

            auto result=rpc.call(
                "submitblock",
                json::array({hex(block)})
            );

            if(result.is_null()) {
                ++accepted;

                dashboard.result(
                    true,true,
                    "#"+std::to_string(height),
                    achieved,required,false
                );

                log(
                    "BLOCK ACCEPTED | height ",
                    height,
                    " | accepted ",accepted,
                    " | achieved diff ",ui_exact(achieved),
                    " | target diff ",ui_exact(required)
                );
            } else {
                ++rejected;

                dashboard.result(
                    false,true,
                    "#"+std::to_string(height),
                    achieved,required,false
                );

                log(
                    "BLOCK REJECTED | height ",
                    height,
                    " | reason ",
                    result.dump()
                );

                throw std::runtime_error(
                    "Daemon rejected block candidate"
                );
            }

            next_poll=Clock::now();

            break;
        }

        auto now=Clock::now();

        if(!job || now>=next_poll) {
            bool update=!job || now>=refresh;

            if(!update) {
                auto best=rpc.call("getbestblockhash");

                require(
                    best.is_string(),
                    "Invalid best block hash"
                );

                update=
                    best.get<std::string>()!=
                    job->previous_hash;
            }

            if(update) {
                auto next=parse_rpc_template(
                    rpc.block_template(),
                    spk
                );

                log(
                    "RPC job | height ",
                    next->height,
                    " | bits ",
                    hex32(next->bits),
                    " | seed ",
                    hex(next->seed).substr(0,16),
                    " | transactions ",
                    next->transactions.size()
                );

                job=next;

                dashboard.job(
                    job->id,
                    job->height,
                    hex32(job->bits),
                    hex(job->seed),
                    proof_difficulty(job->network_target),
                    0,
                    static_cast<int64_t>(
                        job->transactions.size()
                    )
                );

                engine.publish(job);

                refresh=Clock::now()+
                    std::chrono::seconds(
                        o.template_refresh
                    );
            }

            next_poll=Clock::now()+
                std::chrono::milliseconds(
                    o.poll_interval
                );
        }

        now=Clock::now();

        if(now-last_report>=
           std::chrono::seconds(o.interval)) {

            auto hashes=engine.hash_count();

            auto seconds=
                std::chrono::duration<double>(
                    now-last_report
                ).count();

            std::ostringstream rate;

            rate
                <<std::fixed
                <<std::setprecision(1)
                <<(hashes-previous_hashes)/seconds;

            log(
                rate.str(),
                " H/s | accepted blocks ",
                accepted,
                " | rejected blocks ",
                rejected,
                " | best diff ",
                engine.best_text()
            );

            previous_hashes=hashes;
            last_report=now;
        }

        std::this_thread::sleep_for(50ms);
    }
}

void rpc_selftest(const Bytes& spk)
{
    require(
        height_script(15)==Bytes{0x5f},
        "Block height encoding failed"
    );

    require(
        height_script(128)==Bytes({2,0x80,0}),
        "Block height sign encoding failed"
    );

    Hash seed{};
    seed[0]=3;

    json fixture={
        {"powalgo","kvanta5-randomx-v2"},
        {"height",15},
        {"previousblockhash",std::string(64,'0')},
        {"seedhash",hex(seed)},
        {"version",0x20000000},
        {"curtime",1700000000},
        {"bits","2100ffff"},
        {"coinbasevalue",5000000000LL},
        {"coinbaseaux",json::object()},
        {"transactions",json::array()}
    };

    auto j=parse_rpc_template(fixture,spk);

    require(
        j->seed==seed && j->solo,
        "RPC seed or mining mode mismatch"
    );

    Bytes en2(8,0);

    auto coinbase=j->coinbase(en2);
    auto header=j->header(en2);

    auto expected_merkle=sha256d(coinbase);

    require(
        std::equal(
            expected_merkle.begin(),
            expected_merkle.end(),
            header.begin()+36
        ),
        "RPC coinbase Merkle root mismatch"
    );

    Share share{
        0,j->id,hex(en2),j->ntime,123,true
    };

    auto block=serialize_rpc_block(*j,share);

    require(
        block.size()==80+1+coinbase.size(),
        "RPC block serialization length mismatch"
    );

    require(
        block[76]==123 &&
        block[77]==0 &&
        block[78]==0 &&
        block[79]==0 &&
        block[80]==1,
        "RPC block nonce or transaction count mismatch"
    );

    bool rejected=false;

    try {
        fixture["powalgo"]="sha256d";
        parse_rpc_template(fixture,spk);
    } catch(...) {
        rejected=true;
    }

    require(
        rejected,
        "Non-RandomX template was accepted"
    );

    fixture["powalgo"]="kvanta5-randomx-v2";

    rejected=false;

    try {
        fixture["default_witness_commitment"]="6a";
        parse_rpc_template(fixture,spk);
    } catch(...) {
        rejected=true;
    }

    require(
        rejected,
        "Witness commitment was accepted"
    );

    log("RPC non-witness block construction verified");
}
