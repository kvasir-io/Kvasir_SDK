// OnStarvation::StopFeeding (Health/Policies.hpp), the default reaction, in an image with a fatal start (a product's safe
// state): the outputs are off when the check starves, not when the watchdog bites - no panic dispatch follows that
// would switch them off later. Built twice: as a release image (no USE_UC_LOG, no line) and with USE_UC_LOG against
// support/uc_log_stub, where the start comes before the crit line.
#ifdef USE_UC_LOG
    #include "uc_log/uc_log.hpp"   // the stub (tests/support/uc_log_stub)
#endif
#include "kvasir/Health/Health.hpp"
#include "support/FakeClock.hpp"
#include "test_harness.hpp"

#include <chrono>
#include <string>
#include <string_view>

namespace H = Kvasir::Health;
using namespace std::chrono_literals;

namespace {
#ifdef USE_UC_LOG
static_assert(stub::isStub,
              "the uc_log stub, not uc_log's own header");
std::string& events = stub::events;
#else
std::string events;
#endif

bool outputOn = false;

// what a product injects: its outputs off, idempotent
struct OutputsOff {
    static void operator()() {
        outputOn = false;
        events += 'S';
    }
};
}   // namespace

template<>
struct Kvasir::Panic::FatalStartReaction<Kvasir::Tag::User> {
    using type = OutputsOff;
};

namespace {
using FakeClock = Kvasir::Test::FakeClockT<std::chrono::milliseconds>;

struct FakeWatchdog {
    static constexpr auto timeout = 500ms;
    static inline int     feeds   = 0;

    static void feed() { ++feeds; }
};

struct LoopHealth {
    static constexpr std::string_view name           = "loop";
    static constexpr auto             maxInterval    = 50ms;
    static constexpr auto             graceAfterBoot = 0ms;
};

struct FakeStartup {
    template<typename Hook>
    using ExtendsOn = brigand::list<H::Check<LoopHealth>>;

    template<typename Hook>
    static void run() {}
};

// no StarvationReaction here: the default is what the test is about
using Sup = H::Supervisor<FakeStartup, FakeWatchdog, FakeClock>;

void turn(bool beat) {
    FakeClock::advance(10ms);
    if(beat) { H::checkIn<LoopHealth>(); }
    Sup::service();
}
}   // namespace

int main() {
    using Kvasir::Test::test;

    test("a beating check: the output stays on, no fatal start");
    outputOn = true;
    for(int i = 0; i != 20; ++i) { turn(true); }
    CHECK(outputOn && events.empty());

    // a printer listens: the reset that follows is announced to it (no ack comes, on a host the wait is no polls)
    kvasir_announced_reset.armed = Kvasir::AnnouncedReset::hostArmed;

    test("a starved check: the fatal start once, at the starvation, before the line");
    int       feedsAtStarvation = 0;
    int const silentTurns       = [&] {
        for(int i = 1; i <= 50; ++i) {
            turn(false);
            if(!outputOn) {
                feedsAtStarvation = FakeWatchdog::feeds;
                return i;
            }
        }
        return -1;
    }();
    CHECK(silentTurns > 0 && silentTurns <= 7);   // 50 ms and at most two turns
#ifdef USE_UC_LOG
    CHECK(events == "SC");
#else
    CHECK(events == "S");
#endif

    test("the printer is asked to stay away until the watchdog has bitten, and a second more");
    static_assert(FakeWatchdog::timeout == 500ms);
#ifdef USE_UC_LOG
    // 1.5 s in 100 ms units, the first request
    CHECK_EQ(kvasir_announced_reset.request, 15U << 16 | 1U);
#else
    CHECK_EQ(kvasir_announced_reset.request, 0U);   // no log, no printer
#endif

    test("after it: no feed, and the start does not run again");
    for(int i = 0; i != 20; ++i) { turn(true); }
    CHECK_EQ(FakeWatchdog::feeds, feedsAtStarvation);
    CHECK(!outputOn && events.find('S', 1) == std::string::npos);

    return Kvasir::Test::report();
}
