
#pragma once

#include <filesystem>
#include <fstream>
#include <set>
#include <exception>

#ifdef __linux__
#include <sched.h>
#endif

struct MiningCPU {
    int id=-1;
    int node=-1;
    int socket=0;

    std::string core;
    std::string l3;

    unsigned l3_kb=0;
    unsigned tier=0;
};

std::string topology_read(
    const std::filesystem::path& path
) {
    std::ifstream file(path);
    std::string value;

    if(file)
        std::getline(file,value);

    return value;
}

int topology_int(
    const std::filesystem::path& path,
    int fallback
) {
    try {
        auto value=topology_read(path);

        if(!value.empty())
            return std::stoi(value);

    } catch(...) {}

    return fallback;
}

unsigned cache_size_kb(std::string size)
{
    if(size.empty())
        return 0;

    try {
        unsigned value=std::stoul(size);

        if(size.back()=='M' || size.back()=='m')
            value*=1024;

        return value;

    } catch(...) {
        return 0;
    }
}

std::vector<MiningCPU> discover_topology()
{
    std::vector<MiningCPU> result;

#ifdef __linux__

    cpu_set_t allowed;
    CPU_ZERO(&allowed);

    if(sched_getaffinity(
        0,sizeof(allowed),&allowed
    )==0) {

        for(int id=0;id<CPU_SETSIZE;++id) {
            if(!CPU_ISSET(id,&allowed))
                continue;

            MiningCPU cpu;
            cpu.id=id;

            auto path=std::filesystem::path(
                "/sys/devices/system/cpu"
            )/("cpu"+std::to_string(id));

            cpu.socket=topology_int(
                path/"topology/physical_package_id",
                0
            );

            cpu.core=topology_read(
                path/"topology/thread_siblings_list"
            );

            if(cpu.core.empty()) {
                cpu.core=
                    std::to_string(cpu.socket)+":"+
                    std::to_string(
                        topology_int(
                            path/"topology/core_id",id
                        )
                    );
            }

            std::error_code ec;

            for(const auto& entry:
                std::filesystem::directory_iterator(path,ec)) {

                auto name=entry.path().filename().string();

                if(name.rfind("node",0)!=0)
                    continue;

                try {
                    size_t consumed=0;

                    int node=std::stoi(
                        name.substr(4),&consumed
                    );

                    if(consumed==name.size()-4) {
                        cpu.node=node;
                        break;
                    }
                } catch(...) {}
            }

            for(int i=0;i<16;++i) {
                auto index=path/"cache"/(
                    "index"+std::to_string(i)
                );

                if(topology_read(index/"level")!="3")
                    continue;

                cpu.l3=topology_read(
                    index/"shared_cpu_list"
                );

                cpu.l3_kb=cache_size_kb(
                    topology_read(index/"size")
                );

                break;
            }

            if(cpu.l3.empty()) {
                cpu.l3=
                    "socket:"+std::to_string(cpu.socket)+
                    ":node:"+std::to_string(cpu.node);
            }

            result.push_back(std::move(cpu));
        }
    }

#endif

    if(result.empty()) {
        unsigned n=std::max(
            1u,std::thread::hardware_concurrency()
        );

        for(unsigned i=0;i<n;++i) {
            MiningCPU cpu;

            cpu.id=-1;
            cpu.core="fallback:"+std::to_string(i);
            cpu.l3="fallback";

            // Conservative selection without topology data.
            cpu.tier=i<n/2||n==1?0:2;

            result.push_back(std::move(cpu));
        }

        return result;
    }

    std::sort(
        result.begin(),result.end(),
        [](const auto& a,const auto& b){
            return a.id<b.id;
        }
    );

    // Tier 0: physical cores within L3 scratchpad capacity.
    // Tier 1: additional physical cores.
    // Tier 2: SMT siblings.

    std::set<std::string> used_cores;
    std::map<std::string,unsigned> l3_threads;

    for(auto& cpu:result) {
        if(!used_cores.insert(cpu.core).second) {
            cpu.tier=2;
            continue;
        }

        unsigned capacity=cpu.l3_kb
            ?std::max(1u,cpu.l3_kb/2048)
            :4096;

        unsigned used=l3_threads[cpu.l3]++;

        cpu.tier=used<capacity?0:1;
    }

    return result;
}

unsigned automatic_threads()
{
    auto cpus=discover_topology();

    unsigned count=0;

    for(const auto& cpu:cpus)
        if(cpu.tier==0)
            ++count;

    return std::max(1u,count);
}

std::vector<MiningCPU> select_mining_cpus(unsigned count)
{
    auto topology=discover_topology();

    require(
        count<=topology.size(),
        "Requested mining threads exceed available logical CPUs"
    );

    std::vector<MiningCPU> selected;

    for(unsigned tier=0;
        tier<=2 && selected.size()<count;
        ++tier) {

        // First distribute over NUMA domains;
        // within each domain distribute over L3 caches.

        std::map<
            int,
            std::map<
                std::string,
                std::deque<MiningCPU>
            >
        > domains;

        for(const auto& cpu:topology) {
            if(cpu.tier==tier)
                domains[cpu.node][cpu.l3].push_back(cpu);
        }

        std::map<int,std::deque<MiningCPU>> balanced;

        for(auto& [node,caches]:domains) {
            bool more=true;

            while(more) {
                more=false;

                for(auto& [cache,queue]:caches) {
                    if(queue.empty())
                        continue;

                    balanced[node].push_back(
                        std::move(queue.front())
                    );

                    queue.pop_front();
                    more=true;
                }
            }
        }

        bool more=true;

        while(more && selected.size()<count) {
            more=false;

            for(auto& [node,queue]:balanced) {
                if(queue.empty())
                    continue;

                selected.push_back(
                    std::move(queue.front())
                );

                queue.pop_front();
                more=true;

                if(selected.size()==count)
                    break;
            }
        }
    }

    require(
        selected.size()==count,
        "Failed to select requested mining CPUs"
    );

    return selected;
}

void bind_mining_cpu(
    const MiningCPU& cpu,
    bool enable
) {
#ifdef __linux__
    if(!enable || cpu.id<0)
        return;

    require(
        cpu.id<CPU_SETSIZE,
        "CPU ID exceeds affinity capacity"
    );

    cpu_set_t mask;

    CPU_ZERO(&mask);
    CPU_SET(cpu.id,&mask);

    require(
        sched_setaffinity(
            0,sizeof(mask),&mask
        )==0,
        "Failed to bind mining thread to CPU "+
        std::to_string(cpu.id)
    );
#else
    (void)cpu;
    (void)enable;
#endif
}

uint64_t available_memory_mb()
{
#ifdef __linux__

    std::ifstream file("/proc/meminfo");

    std::string line;

    while(std::getline(file,line)) {
        if(line.rfind("MemAvailable:",0)!=0)
            continue;

        std::istringstream input(
            line.substr(
                std::string("MemAvailable:").size()
            )
        );

        uint64_t kb=0;

        input>>kb;

        return kb/1024;
    }

#endif

    return 0;
}

template<class Function>
void kv5_parallel(
    size_t count,
    Function function
) {
    std::vector<std::thread> threads;
    std::vector<std::exception_ptr> errors(count);

    threads.reserve(count);

    try {
        for(size_t i=0;i<count;++i) {
            threads.emplace_back([&,i]{
                try {
                    function(i);
                } catch(...) {
                    errors[i]=std::current_exception();
                }
            });
        }

    } catch(...) {
        for(auto& thread:threads)
            thread.join();

        throw;
    }

    for(auto& thread:threads)
        thread.join();

    for(const auto& error:errors)
        if(error)
            std::rethrow_exception(error);
}

struct MiningGroup {
    int id=0;

    std::vector<size_t> workers;

    randomx_cache* cache=nullptr;
    randomx_dataset* dataset=nullptr;

    bool huge_cache=false;
    bool huge_dataset=false;

    std::atomic<unsigned> huge_vms{0};

    ~MiningGroup() {
        if(dataset)
            randomx_release_dataset(dataset);

        if(cache)
            randomx_release_cache(cache);
    }
};

using GroupPlan=
    std::map<int,std::vector<size_t>>;

GroupPlan make_group_plan(
    const std::vector<MiningCPU>& cpus,
    const std::string& mode
) {
    GroupPlan plan;

    for(size_t i=0;i<cpus.size();++i) {
        int key=0;

        if(mode=="node")
            key=cpus[i].node;

        else if(mode=="socket")
            key=cpus[i].socket;

        plan[key].push_back(i);
    }

    return plan;
}

struct Resources {
    std::vector<MiningCPU> worker_cpus;

    std::vector<
        std::unique_ptr<MiningGroup>
    > groups;

    std::vector<randomx_vm*> vm;

    ~Resources() {
        // Destroy VMs before releasing their datasets.
        for(auto* v:vm)
            if(v)
                randomx_destroy_vm(v);
    }

    void prepare(
        const Hash& seed,
        const Options& options
    ) {
        worker_cpus=select_mining_cpus(options.threads);

        vm.resize(options.threads,nullptr);

        uint64_t dataset_mb=0;

        if(!options.light) {
            uint64_t bytes=
                uint64_t(randomx_dataset_item_count())*
                RANDOMX_DATASET_ITEM_SIZE;

            dataset_mb=(
                bytes+1048575
            )/1048576;
        }

        // Include cache and conservative allocation overhead.
        const uint64_t group_mb=dataset_mb+384;
        const uint64_t worker_mb=
            uint64_t(options.threads)*4;

        const uint64_t available=available_memory_mb();

        uint64_t budget=
            available>1024
                ?available-1024
                :available/2;

        if(options.memory_limit_mb) {
            budget=budget
                ?std::min<uint64_t>(
                    budget,options.memory_limit_mb
                )
                :options.memory_limit_mb;
        }

        auto fits=[&](const GroupPlan& plan){
            uint64_t needed=
                uint64_t(plan.size())*group_mb+
                worker_mb;

            return !budget || needed<=budget;
        };

        std::string mode=options.numa;

        if(!options.affinity) {
            if(mode!="single" && mode!="auto")
                log("NUMA grouping requires CPU affinity");

            mode="single";
        }

        if(std::all_of(
            worker_cpus.begin(),
            worker_cpus.end(),
            [](const auto& cpu){return cpu.id<0;}
        )) {
            mode="single";
        }

        GroupPlan plan;

        if(mode=="auto") {
            if(!available && !options.memory_limit_mb) {
                mode="single";

                plan=make_group_plan(
                    worker_cpus,mode
                );

            } else {
                for(const std::string candidate:
                    {"node","socket","single"}) {

                    auto proposed=make_group_plan(
                        worker_cpus,candidate
                    );

                    if(fits(proposed)) {
                        mode=candidate;
                        plan=std::move(proposed);
                        break;
                    }
                }
            }

        } else {
            plan=make_group_plan(worker_cpus,mode);
        }

        require(
            !plan.empty() && fits(plan),
            "Not enough free memory. Close other programs, or set \"light_mode\": true (much slower)"
        );

        log(
            "RandomX topology: ",
            options.threads," threads | ",
            plan.size()," dataset group(s) | ",
            mode," mode | affinity=",
            options.affinity
        );

        log(
            "Estimated peak mining memory: ",
            plan.size()*group_mb+worker_mb,
            " MiB"
        );

        for(auto& [id,workers]:plan) {
            auto group=std::make_unique<MiningGroup>();

            group->id=id;
            group->workers=std::move(workers);

            std::ostringstream list;

            for(size_t worker:group->workers) {
                const auto& cpu=worker_cpus[worker];

                if(list.tellp()>0)
                    list<<",";

                list<<cpu.id;
            }

            log(
                "Dataset group ",id,
                " | ",group->workers.size(),
                " threads | CPUs ",list.str()
            );

            groups.push_back(std::move(group));
        }

        const auto base_flags=
            randomx_get_flags()|RANDOMX_FLAG_V2;

        const auto pages=options.huge
            ?RANDOMX_FLAG_LARGE_PAGES
            :RANDOMX_FLAG_DEFAULT;

        // Initialize independent groups concurrently.
        // Allocations and initialization execute on
        // CPUs belonging to the relevant NUMA domain.

        kv5_parallel(
            groups.size(),
            [&](size_t group_index) {

                auto& group=*groups[group_index];

                bind_mining_cpu(
                    worker_cpus[group.workers.front()],
                    options.affinity
                );

                if(options.huge) {
                    group.cache=randomx_alloc_cache(
                        base_flags|pages
                    );

                    group.huge_cache=
                        group.cache!=nullptr;
                }

                if(!group.cache)
                    group.cache=randomx_alloc_cache(
                        base_flags
                    );

                require(
                    group.cache!=nullptr,
                    "RandomX cache allocation failed"
                );

                randomx_init_cache(
                    group.cache,
                    seed.data(),
                    seed.size()
                );

                auto flags=base_flags;

                if(!options.light) {

                    if(options.huge) {
                        group.dataset=
                            randomx_alloc_dataset(pages);

                        group.huge_dataset=
                            group.dataset!=nullptr;
                    }

                    if(!group.dataset) {
                        group.dataset=
                            randomx_alloc_dataset(
                                RANDOMX_FLAG_DEFAULT
                            );
                    }

                    require(
                        group.dataset!=nullptr,
                        "RandomX dataset allocation failed"
                    );

                    const uint64_t items=
                        randomx_dataset_item_count();

                    // First-touch dataset initialization on
                    // CPUs assigned to this dataset group.

                    kv5_parallel(
                        group.workers.size(),
                        [&](size_t local_index) {

                            size_t worker=
                                group.workers[local_index];

                            bind_mining_cpu(
                                worker_cpus[worker],
                                options.affinity
                            );

                            uint64_t begin=
                                items*local_index/
                                group.workers.size();

                            uint64_t end=
                                items*(local_index+1)/
                                group.workers.size();

                            randomx_init_dataset(
                                group.dataset,
                                group.cache,
                                static_cast<unsigned long>(begin),
                                static_cast<unsigned long>(end-begin)
                            );
                        }
                    );

                    randomx_release_cache(group.cache);
                    group.cache=nullptr;

                    flags|=RANDOMX_FLAG_FULL_MEM;
                }

                // Allocate each VM on its assigned CPU,
                // rather than allocating every VM from the
                // unpinned manager thread.

                kv5_parallel(
                    group.workers.size(),
                    [&](size_t local_index) {

                        size_t worker=
                            group.workers[local_index];

                        bind_mining_cpu(
                            worker_cpus[worker],
                            options.affinity
                        );

                        randomx_vm* instance=nullptr;

                        if(options.huge) {
                            instance=randomx_create_vm(
                                flags|pages,
                                group.cache,
                                group.dataset
                            );

                            if(instance)
                                ++group.huge_vms;
                        }

                        if(!instance) {
                            instance=randomx_create_vm(
                                flags,
                                group.cache,
                                group.dataset
                            );
                        }

                        require(
                            instance!=nullptr,
                            "RandomX VM allocation failed"
                        );

                        vm[worker]=instance;
                    }
                );

                log(
                    "Dataset group ",group.id,
                    " ready | huge cache=",
                    group.huge_cache,
                    " | huge dataset=",
                    group.huge_dataset,
                    " | huge VMs=",
                    group.huge_vms.load(),
                    "/",group.workers.size()
                );
            }
        );

        unsigned huge_datasets=0;
        unsigned huge_caches=0;
        unsigned huge_vms=0;

        for(const auto& group:groups) {
            huge_datasets+=group->huge_dataset?1:0;
            huge_caches+=group->huge_cache?1:0;
            huge_vms+=group->huge_vms.load();
        }

        dashboard.resource_info(
            groups.size(),
            huge_caches,
            huge_datasets,
            huge_vms,
            options.threads,
            mode
        );

        log(
            "RandomX v2 ready: ",
            options.threads," threads, ",
            options.light?"light":"full dataset",
            ", JIT=",
            bool(base_flags&RANDOMX_FLAG_JIT),
            ", AES=",
            bool(base_flags&RANDOMX_FLAG_HARD_AES),
            ", NUMA groups=",groups.size()
        );
    }
};
