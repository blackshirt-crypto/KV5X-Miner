
#pragma once

#include <ctime>
#include <cstdio>
#include <utility>

#ifdef _WIN32
#include <windows.h>
#else
#include <sys/ioctl.h>
#include <unistd.h>
#endif

std::string ui_number(long double number)
{
    if(!std::isfinite(number))
        return "--";

    const char* suffix[]={
        "","K","M","G","T","P","E"
    };

    unsigned unit=0;

    while(std::fabs(number)>=1000 && unit<6) {
        number/=1000;
        ++unit;
    }

    std::ostringstream out;

    out<<std::fixed
       <<std::setprecision(unit?2:0)
       <<number
       <<suffix[unit];

    return out.str();
}

std::string ui_diff(long double difficulty)
{
    return difficulty>0
        ?ui_number(difficulty)
        :"--";
}

std::string ui_exact(long double difficulty)
{
    if(difficulty<=0)
        return "--";

    std::ostringstream out;

    out<<std::fixed
       <<std::setprecision(2)
       <<difficulty;

    return out.str();
}

std::string ui_duration(uint64_t seconds)
{
    const auto days=seconds/86400;
    const auto hours=(seconds/3600)%24;
    const auto minutes=(seconds/60)%60;

    std::ostringstream out;

    if(days)
        out<<days<<"d ";

    out<<std::setw(2)<<std::setfill('0')<<hours
       <<":"
       <<std::setw(2)<<minutes
       <<":"
       <<std::setw(2)<<seconds%60;

    return out.str();
}

// Prevent RPC or pool-provided text from injecting
// terminal control sequences.

std::string ui_safe(std::string text)
{
    for(auto& ch:text) {
        unsigned char byte=static_cast<unsigned char>(ch);

        if(byte<32 || byte>126)
            ch=' ';
    }

    return text;
}

class TerminalDashboard {
    struct State {
        std::string mode,network,worker,address,endpoint;
        std::string status="Initializing";
        std::string numa;
        std::string job_id;
        std::string bits;
        std::string seed;
        std::string last_proof="No accepted block or share yet";

        unsigned threads=0;
        unsigned threads_available=0;

        bool light=false;
        bool affinity=false;

        size_t groups=0;

        unsigned huge_caches=0;
        unsigned huge_datasets=0;
        unsigned huge_vms=0;
        unsigned vm_count=0;

        int64_t height=-1;
        int64_t transactions=-1;

        uint64_t hashes=0;
        uint64_t accepted=0;
        uint64_t rejected=0;
        uint64_t blocks=0;
        size_t pending=0;

        long double network_diff=0;
        long double pool_diff=0;
        long double best=0;
        long double job_best=0;

        Clock::time_point job_started=Clock::now();
    };

    State state;

    std::mutex mutex;
    std::condition_variable wake;

    struct Event {
        int64_t time;       // unix seconds
        std::string type;   // accepted, rejected, block, best, error, info
        std::string text;
        std::string clock;  // uptime when it happened
        double difficulty;  // 0 when it does not apply
    };

    static constexpr size_t EVENT_HISTORY=50;

    std::deque<Event> events;

    bool active=false;    // the full-screen view is on
    bool tracking=false;  // the screen or the stats file needs the numbers

    std::string stats_path;
    int64_t started_unix=0;
    bool color=true;

    unsigned refresh_ms=500;
    unsigned event_limit=12;
    unsigned rate_window=10;

    std::atomic<bool> running{false};

    std::thread renderer;

    Clock::time_point started=Clock::now();

    int previous_columns=0;
    int previous_rows=0;

#ifdef _WIN32
    HANDLE console=INVALID_HANDLE_VALUE;
    DWORD original_mode=0;
#endif

    static bool begins(
        const std::string& text,
        const std::string& prefix
    ) {
        return text.rfind(prefix,0)==0;
    }

    bool initialize_terminal()
    {
#ifdef _WIN32
        console=GetStdHandle(STD_OUTPUT_HANDLE);

        if(console==INVALID_HANDLE_VALUE ||
           !GetConsoleMode(console,&original_mode))
            return false;

        constexpr DWORD vt_processing=0x0004;

        if(!SetConsoleMode(
            console,original_mode|vt_processing
        ))
            return false;

        return true;
#else
        if(!isatty(STDOUT_FILENO))
            return false;

        auto* term=std::getenv("TERM");

        return !term || std::string(term)!="dumb";
#endif
    }

    std::pair<int,int> terminal_size()
    {
#ifdef _WIN32
        CONSOLE_SCREEN_BUFFER_INFO info{};

        if(GetConsoleScreenBufferInfo(console,&info)) {
            return {
                info.srWindow.Right-info.srWindow.Left+1,
                info.srWindow.Bottom-info.srWindow.Top+1
            };
        }
#else
        winsize size{};

        if(ioctl(STDOUT_FILENO,TIOCGWINSZ,&size)==0 &&
           size.ws_col && size.ws_row) {

            return {
                static_cast<int>(size.ws_col),
                static_cast<int>(size.ws_row)
            };
        }
#endif
        return {80,24};
    }

    void restore_terminal()
    {
        std::cout
            <<"\x1b[0m"
            <<"\x1b[?25h"
            <<"\x1b[?1049l"
            <<std::flush;

#ifdef _WIN32
        if(console!=INVALID_HANDLE_VALUE)
            SetConsoleMode(console,original_mode);
#endif
    }

    void event_locked(
        const std::string& message,
        const std::string& type="info",
        long double difficulty=0
    )
    {
        auto elapsed=
            std::chrono::duration_cast<std::chrono::seconds>(
                Clock::now()-started
            ).count();

        events.push_back({
            int64_t(std::time(nullptr)),
            type,
            ui_safe(message).substr(0,240),
            ui_duration(elapsed),
            double(difficulty)
        });

        while(events.size()>EVENT_HISTORY)
            events.pop_front();
    }

    // Writes the numbers for a web page or script to read. The file is
    // swapped in whole, so a reader never sees half of it. No passwords.
    void write_stats(
        const State& s,
        const std::deque<Event>& recent,
        double rate,
        bool alive
    ) {
        const auto now=Clock::now();

        auto seconds=[&](Clock::time_point since) {
            return std::chrono::duration<double>(now-since).count();
        };

        const double uptime=seconds(started);
        const bool has_job=!s.bits.empty();

        auto known=[](bool ok,json value) {
            return ok?value:json(nullptr);
        };

        auto endpoint=s.endpoint;
        auto at=endpoint.rfind('@');

        if(at!=std::string::npos)
            endpoint.erase(0,at+1);

        json list=json::array();

        for(const auto& e:recent)
            list.push_back({
                {"time",e.time},{"type",e.type},{"text",e.text},
                {"difficulty",known(e.difficulty>0,e.difficulty)}
            });

        json out={
            {"schema",1},
#ifdef _WIN32
            {"pid",int64_t(GetCurrentProcessId())},
#else
            {"pid",int64_t(getpid())},
#endif
            {"version",KV5X_VERSION},
            {"time",int64_t(std::time(nullptr))},
            {"started",started_unix},
            {"uptime",int64_t(uptime)},
            {"running",alive},
            {"status",alive?s.status:"Stopped"},
            {"mode",s.mode},
            {"network",s.network},
            {"worker",s.worker},
            {"address",s.address},
            {"endpoint",endpoint},
            {"threads",s.threads},
            {"threads_available",known(s.threads_available>0,s.threads_available)},
            {"light_mode",s.light},
            {"hashrate",alive?rate:0.0},
            {"hashrate_avg",uptime>0?s.hashes/uptime:0.0},
            {"hashes",s.hashes},
            {"accepted",s.accepted},
            {"rejected",s.rejected},
            {"blocks_found",s.blocks},
            {"pending",s.pending},
            {"best",known(s.best>0,double(s.best))},
            {"job",{
                {"height",known(s.height>=0,s.height)},
                {"bits",known(has_job,s.bits)},
                {"network_difficulty",known(has_job,double(s.network_diff))},
                {"pool_difficulty",known(s.pool_diff>0,double(s.pool_diff))},
                {"best",known(s.job_best>0,double(s.job_best))},
                {"age",known(has_job,int64_t(seconds(s.job_started)))}
            }},
            {"events",list}
        };

        const auto temporary=stats_path+".tmp";

        {
            std::ofstream file(temporary,std::ios::trunc);

            // A full disk must not stop the mining, so just try again later.
            if(!(file<<out.dump(1,' ',false,json::error_handler_t::replace)<<'\n'))
                return;
        }

#ifdef _WIN32
        std::remove(stats_path.c_str());
#endif
        std::rename(temporary.c_str(),stats_path.c_str());
    }

    void render_loop(bool screen)
    {
        using Sample=std::pair<
            Clock::time_point,uint64_t
        >;

        std::deque<Sample> samples;
        auto next_stats=Clock::now();

        while(running.load()) {
            State snapshot;
            std::deque<Event> recent;

            {
                std::lock_guard<std::mutex> lock(mutex);

                snapshot=state;
                recent=events;
            }

            auto now=Clock::now();

            samples.emplace_back(now,snapshot.hashes);

            const auto cutoff=
                now-std::chrono::seconds(rate_window);

            while(samples.size()>2 &&
                  samples[1].first<=cutoff)
                samples.pop_front();

            double current_rate=0;

            if(samples.size()>1) {
                const double seconds=
                    std::chrono::duration<double>(
                        now-samples.front().first
                    ).count();

                if(seconds>0)
                    current_rate=
                        (snapshot.hashes-
                         samples.front().second)/seconds;
            }

            if(!stats_path.empty() && now>=next_stats) {
                write_stats(snapshot,recent,current_rate,true);
                next_stats=now+std::chrono::seconds(1);
            }

            if(!screen) {
                std::unique_lock<std::mutex> lock(mutex);

                wake.wait_for(
                    lock,
                    std::chrono::milliseconds(refresh_ms),
                    [&]{return !running.load();}
                );
                continue;
            }

            const auto uptime=
                std::chrono::duration_cast<
                    std::chrono::seconds
                >(now-started).count();

            const double elapsed=
                std::chrono::duration<double>(
                    now-started
                ).count();

            const double session_rate=elapsed>0
                ?snapshot.hashes/elapsed
                :0;

            const auto job_age=
                std::chrono::duration_cast<
                    std::chrono::seconds
                >(now-snapshot.job_started).count();

            auto [columns,rows]=terminal_size();

            columns=std::max(10,columns);
            rows=std::max(1,rows);

            using Line=std::pair<
                std::string,const char*
            >;

            std::vector<Line> lines;

            auto line=[&](
                const std::string& text,
                const char* style=""
            ) {
                lines.emplace_back(text,style);
            };

            const std::string separator(
                std::max(1,columns-1),'-'
            );

            line(
                " KV5X "+std::string(KV5X_VERSION)+" | RANDOMX V2 | "+
                (snapshot.mode=="solo"?"SOLO":
                 snapshot.mode=="pplns"?"PPLNS":snapshot.mode)+
                " / "+snapshot.network+
                " | "+snapshot.status,
                "\x1b[1;38;2;0;223;255m"
            );

            line(
                " Worker: "+snapshot.worker+
                " | Uptime: "+ui_duration(uptime)+
                " | "+snapshot.endpoint,
                "\x1b[38;2;85;170;255m"
            );

            line(separator,"\x1b[38;2;85;170;255m");

            line(
                " HASHRATE  "+ui_number(current_rate)+" H/s"+
                " ("+std::to_string(rate_window)+"s)"+
                "  |  Session avg "+ui_number(session_rate)+
                " H/s  |  Hashes "+ui_number(snapshot.hashes),
                "\x1b[1;38;2;0;223;255m"
            );

            line(
                " CPU       "+std::to_string(snapshot.threads)+
                (snapshot.threads_available
                    ?" of "+std::to_string(snapshot.threads_available)
                    :"")+
                " threads  |  "+
                (snapshot.light?"light memory":"full dataset")+
                "  |  NUMA "+snapshot.numa+
                "  |  affinity "+
                (snapshot.affinity?"ON":"OFF")
            );

            line(
                " MEMORY    Groups "+
                std::to_string(snapshot.groups)+
                "  |  Huge caches "+
                std::to_string(snapshot.huge_caches)+
                "/"+std::to_string(snapshot.groups)+
                "  |  Huge datasets "+
                std::to_string(snapshot.huge_datasets)+
                "/"+std::to_string(snapshot.groups)+
                "  |  Huge VMs "+
                std::to_string(snapshot.huge_vms)+
                "/"+std::to_string(snapshot.vm_count)
            );

            line(separator,"\x1b[38;2;85;170;255m");

            std::string job_label=
                snapshot.height>=0
                    ?"Block #"+std::to_string(snapshot.height)
                    :"Job "+snapshot.job_id;

            line(
                " JOB       "+job_label+
                "  |  Bits "+snapshot.bits+
                "  |  Age "+ui_duration(job_age)+
                (snapshot.transactions>=0
                    ?"  |  TX "+
                     std::to_string(snapshot.transactions)
                    :""),
                "\x1b[38;2;255;170;51m"
            );

            line(
                " TARGET    Network diff "+
                ui_diff(snapshot.network_diff)+
                (snapshot.pool_diff>0
                    ?"  |  Pool diff "+
                     ui_diff(snapshot.pool_diff)
                    :"")+
                "  |  Seed "+snapshot.seed.substr(0,16)
            );

            line(
                " BEST      Lifetime "+
                ui_diff(snapshot.best)+
                "  |  Current job "+
                ui_diff(snapshot.job_best)+
                (snapshot.network_diff>0 && snapshot.best>0
                    ?"  |  "+
                     ui_exact(
                         snapshot.best/snapshot.network_diff
                     )+"x current target"
                    :""),
                "\x1b[1;38;2;255;170;51m"
            );

            if((snapshot.mode=="solo" || snapshot.mode=="pplns")) {
                line(
                    " RESULTS   Accepted shares "+
                    std::to_string(snapshot.accepted)+
                    "  |  Rejected "+
                    std::to_string(snapshot.rejected)+
                    "  |  Blocks found "+
                    std::to_string(snapshot.blocks)+
                    "  |  Pending "+
                    std::to_string(snapshot.pending),
                    "\x1b[1;38;2;68;255;119m"
                );
            } else {
                line(
                    " RESULTS   Blocks found "+
                    std::to_string(snapshot.blocks)+
                    "  |  Rejected "+
                    std::to_string(snapshot.rejected),
                    "\x1b[1;38;2;68;255;119m"
                );
            }

            line(" LAST      "+snapshot.last_proof);

            line(separator,"\x1b[38;2;85;170;255m");
            line(" RECENT EVENTS","\x1b[1;38;2;85;170;255m");

            // start.sh passes the web page's address along.
            const char* page=std::getenv("KV5X_WEB_PAGE");
            const size_t footer=page && *page?2:1;

            size_t room=static_cast<size_t>(rows)>lines.size()+footer
                ?rows-lines.size()-footer
                :0;

            size_t visible=std::min({
                room,recent.size(),size_t(event_limit)
            });

            for(size_t i=recent.size()-visible;
                i<recent.size();++i) {

                const auto& event=recent[i];

                const char* style="";

                if(event.type=="block")
                    style="\x1b[1;38;2;255;221;51m";

                else if(event.type=="accepted")
                    style="\x1b[38;2;68;255;119m";

                else if(event.type=="rejected" ||
                        event.type=="error")
                    style="\x1b[38;2;255;85;85m";

                else if(event.type=="best")
                    style="\x1b[38;2;255;170;51m";

                line(" ["+event.clock+"] "+event.text,style);
            }

            if(footer==2 && lines.size()+1<static_cast<size_t>(rows)) {
                line(
                    " Web page: "+std::string(page),
                    "\x1b[38;2;0;223;255m"
                );
            }

            if(lines.size()<static_cast<size_t>(rows)) {
                line(
                    " Ctrl+C: stop miner | "+
                    snapshot.address,
                    "\x1b[38;2;85;170;255m"
                );
            }

            if(lines.size()>static_cast<size_t>(rows))
                lines.resize(rows);

            std::ostringstream frame;

            if(columns!=previous_columns ||
               rows!=previous_rows) {

                frame<<"\x1b[2J";

                previous_columns=columns;
                previous_rows=rows;
            }

            // Address each row directly. No newline output
            // is used while the dashboard is active.

            for(size_t i=0;i<lines.size();++i) {
                auto text=ui_safe(lines[i].first);

                if(text.size()>static_cast<size_t>(columns-1))
                    text.resize(columns-1);

                frame<<"\x1b["<<(i+1)<<";1H"
                     <<"\x1b[2K";

                if(color)
                    frame<<lines[i].second;

                frame<<text<<"\x1b[0m";
            }

            if(lines.size()<static_cast<size_t>(rows)) {
                frame<<"\x1b["<<(lines.size()+1)<<";1H"
                     <<"\x1b[J";
            }

            std::cout<<frame.str()<<std::flush;

            std::unique_lock<std::mutex> lock(mutex);

            wake.wait_for(
                lock,
                std::chrono::milliseconds(refresh_ms),
                [&]{return !running.load();}
            );
        }
    }

public:
    ~TerminalDashboard()
    {
        stop();
    }

    void start(
        const std::string& ui_mode,
        bool use_color,
        unsigned refresh,
        unsigned max_events,
        unsigned report_interval,
        const std::string& mode,
        const std::string& network,
        const std::string& worker,
        const std::string& address,
        const std::string& endpoint,
        unsigned threads,
        bool light,
        const std::string& numa,
        bool affinity,
        const std::string& stats_file
    ) {
        const bool screen=
            ui_mode!="plain" && initialize_terminal();

        if(!screen && stats_file.empty())
            return;

        {
            std::lock_guard<std::mutex> lock(mutex);

            color=use_color;
            refresh_ms=refresh;
            event_limit=max_events;
            rate_window=std::max(1u,report_interval);

            state.mode=mode;
            state.network=network;
            state.worker=worker.empty()?"default":worker;
            state.address=address;
            state.endpoint=endpoint;
            state.threads=threads;
            state.threads_available=
                std::thread::hardware_concurrency();
            state.light=light;
            state.numa=numa;
            state.affinity=affinity;

            started=Clock::now();
            started_unix=int64_t(std::time(nullptr));
            stats_path=stats_file;
            tracking=true;
            active=screen;
        }

        if(screen) std::cout
            <<"\x1b[?1049h"
            <<"\x1b[?25l"
            <<"\x1b[2J"
            <<"\x1b[H"
            <<std::flush;

        running=true;

        try {
            renderer=std::thread(
                [this,screen]{render_loop(screen);}
            );

        } catch(...) {
            running=false;

            {
                std::lock_guard<std::mutex> lock(mutex);
                active=false;
                tracking=false;
            }

            if(screen)
                restore_terminal();

            throw;
        }
    }

    void stop()
    {
        {
            std::lock_guard<std::mutex> lock(mutex);

            if(!tracking)
                return;
        }

        running=false;
        wake.notify_all();

        if(renderer.joinable())
            renderer.join();

        State final_state;
        std::string benchmark_result;
        bool screen=false;

        {
            std::lock_guard<std::mutex> lock(mutex);

            final_state=state;

            for(auto it=events.rbegin();
                it!=events.rend();++it) {

                if(it->text.find("Benchmark:")!=
                    std::string::npos) {

                    benchmark_result=it->text;
                    break;
                }
            }

            if(!stats_path.empty())
                write_stats(state,events,0,false);

            screen=active;
            active=false;
            tracking=false;
        }

        if(!screen)
            return;

        restore_terminal();

        if(!benchmark_result.empty()) {
            std::cout<<benchmark_result<<'\n';
        } else {
            std::cout
                <<"KV5X stopped | hashes "
                <<ui_number(final_state.hashes)
                <<" | accepted "
                <<final_state.accepted
                <<" | rejected "
                <<final_state.rejected
                <<" | best diff "
                <<ui_diff(final_state.best)
                <<'\n';
        }

        std::cout<<std::flush;
    }

    void message(const std::string& message)
    {
        std::lock_guard<std::mutex> lock(mutex);

        if(!active) {
            std::cout<<ui_safe(message)<<std::endl;

            if(!tracking)
                return;
        }

        // Periodic and duplicate job messages are not events.
        // Their information is shown in fixed dashboard fields.

        if(message.find(" H/s | accepted ")!=
            std::string::npos ||
           begins(message,"RPC job |") ||
           begins(message,"Job ") ||
           begins(message,"BLOCK ACCEPTED |") ||
           begins(message,"BLOCK REJECTED |") ||
           begins(message,"Accepted share #") ||
           begins(message,"BLOCK FOUND, accepted"))
            return;

        if(begins(message,"Preparing seed"))
            state.status="Preparing RandomX datasets";

        else if(begins(message,"RandomX v2 ready"))
            state.status="Mining";

        else if(begins(message,"Session ended") ||
                begins(message,"Pool session ended"))
            state.status="Disconnected";

        else if(begins(message,"Retrying"))
            state.status="Reconnecting";

        else if(begins(message,"RPC payout address verified"))
            state.status="RPC connected";

        event_locked(
            message,
            begins(message,"Session ended") ||
            begins(message,"WARNING")?"error":"info"
        );
    }

    void phase(const std::string& value)
    {
        std::lock_guard<std::mutex> lock(mutex);

        if(tracking)
            state.status=value;
    }

    void resource_info(
        size_t groups,
        unsigned caches,
        unsigned datasets,
        unsigned vms,
        unsigned total_vms,
        const std::string& numa_mode
    ) {
        std::lock_guard<std::mutex> lock(mutex);

        if(!tracking)
            return;

        state.groups=groups;
        state.huge_caches=caches;
        state.huge_datasets=datasets;
        state.huge_vms=vms;
        state.vm_count=total_vms;
        state.numa=numa_mode;
    }

    void job(
        const std::string& id,
        int64_t height,
        const std::string& bits,
        const std::string& seed,
        long double difficulty,
        long double pool_difficulty,
        int64_t transactions
    ) {
        std::lock_guard<std::mutex> lock(mutex);

        if(!tracking)
            return;

        if(state.job_id!=id ||
           state.height!=height) {

            state.job_started=Clock::now();
            state.job_best=0;

            event_locked(
                (height>=0 && state.height!=height
                    ?"New block #"+std::to_string(height)
                    :"New job "+id)+
                " | network diff "+
                ui_diff(difficulty)
            );
        }

        state.status="Mining";
        state.job_id=id;
        state.height=height;
        state.bits=bits;
        state.seed=seed;
        state.transactions=transactions;
        state.network_diff=difficulty;
        state.pool_diff=pool_difficulty;
    }

    void telemetry(
        uint64_t hashes,
        long double best,
        long double job_best
    ) {
        std::lock_guard<std::mutex> lock(mutex);

        if(!tracking)
            return;

        state.hashes=hashes;
        state.best=best;
        state.job_best=job_best;
    }

    void pending(size_t count)
    {
        std::lock_guard<std::mutex> lock(mutex);

        if(active)
            state.pending=count;
    }

    void best_record(long double difficulty)
    {
        std::lock_guard<std::mutex> lock(mutex);

        if(tracking)
            event_locked(
                "NEW BEST DIFF "+ui_exact(difficulty),
                "best",
                difficulty
            );
    }

    void result(
        bool accepted,
        bool block,
        const std::string& id,
        long double achieved,
        long double required,
        bool stratum
    ) {
        std::lock_guard<std::mutex> lock(mutex);

        if(!tracking)
            return;

        if(accepted) {
            ++state.accepted;

            if(block)
                ++state.blocks;

        } else {
            ++state.rejected;
        }

        const std::string kind=block?"BLOCK":"SHARE";

        std::string proof=
            kind+" "+id+
            " | diff "+ui_exact(achieved);

        if(required>0)
            proof+=" | "+
                ui_exact(achieved/required)+"x target";

        if(accepted)
            state.last_proof=proof;

        // A pool or wallet accepted it. It can still lose to another block.
        if(accepted && block)
            event_locked(
                "BLOCK FOUND "+id+" | accepted by "+
                (stratum?"pool":"node")+
                " | diff "+ui_exact(achieved),
                "block",
                achieved
            );
        else
            event_locked(
                (accepted?"ACCEPTED ":"REJECTED ")+proof,
                accepted?"accepted":"rejected",
                achieved
            );
    }
};

TerminalDashboard dashboard;

struct DashboardScope {
    ~DashboardScope() {
        dashboard.stop();
    }
};
