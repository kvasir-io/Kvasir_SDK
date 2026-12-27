#pragma once
// A reset the firmware does to itself, announced to the debug probe first.
//
// Why: on the RP2040, a J-Link access while the chip resets itself (a watchdog reboot, the boot
// ROM's reset_to_usb_boot) fails, and SEGGER's DLL then "recovers" the chip through the Rescue
// Debug Port. That sets CHIP_RESET.PSM_RESTART_FLAG (RP2040 data sheet 2.3.4.2 "Rescue DP" and the
// CHIP_RESET register, md l.8814 / l.9217), and the boot ROM parks core 0 in its safe loop (wfi at
// 0x30) instead of booting or entering BOOTSEL. The DLL cannot be told not to, so the firmware and
// the log printer (uc_log) agree that the probe stays off the chip while it resets:
//
//   firmware                                     printer (uc_log's reader)
//   ------------------------------------------   ------------------------------------------------
//                                                at each session start: finds `kvasir_announced_
//                                                reset` in the map file; if the magic is there,
//                                                writes armed = hostArmed
//   announce(): armed == hostArmed? else return
//   request = {stay away, sequence + 1}
//   spin until ack == request (bounded)          polls the block every few ms; on request != ack:
//                                                drains RTT, stops RTT, writes ack = request, and
//                                                closes the J-Link session (JLINK_Close)
//   spin a short grace for that close
//   return - the caller resets at once           touches nothing for ~1.5 s (or the time asked
//                                                for), then reconnects and waits for the RTT
//                                                control block of the new boot
//
// `request` is two halves: bits 15:0 a sequence number (never 0), bits 31:16 how long the printer
// is asked to stay off the chip, in 100 ms units (0: its default, 1.5 s). A reset later than that
// (a watchdog timeout left to run out) asks for longer. The printer acks the whole word.
//
// "Is a debugger there?" is the core's Core::haltingDebug() (cortex_common/Debug.hpp, which has the sources):
// `unknown` where software cannot read DHCSR (the Cortex-M0+, the Cortex-M4), so the printer says it is
// there by writing `armed`. Where the core reads DHCSR.C_DEBUGEN (the Cortex-M33) it is checked as
// well: a probe that went away and cleared it costs no wait.
//
// Placement: .data, constant-initialised, so every boot starts with {Magic, 0, 0, 0}: not armed,
// request == ack. A stale block left in RAM (a reset into BOOTSEL) costs at most one needless
// pause of a printer that reconnects to the boot ROM.
//
// Only announce() references the block: a firmware that never calls it has none (--gc-sections).
// Without USE_UC_LOG there is no RTT a printer could run a session on, so nothing can arm the
// block: announce(), printerListening() and waitForPrinter() are constants and the block is gone.
// All accesses are volatile, which keeps LTO from splitting or folding it.
//
// announce() is safe from a panic or fault handler: interrupts may be masked, no logging, no
// allocation, no clock set-up - memory and register accesses only. Its waits are timed by a free-running
// microsecond counter when the chip package provides one (kvasir_announced_reset_time_us(), a register read) and it
// runs; else, or while it stands still, by counted polls at the chip's fastest clock (Register::CpuHzCeiling<Tag::User>,
// the hook chip/WaitBounds.hpp specialises; kvasir/Port/Hooks.hpp). Interrupts are masked while it waits,
// so interrupt load cannot stretch a wait past the host's pause; a caller that goes on (not armed, timed out) had
// them masked for at most the ack wait.
//
// The image's watchdog is fed while it waits, once a poll (WatchdogFor below, which the application binds): an armed
// block whose printer does not answer costs the whole ack wait, longer than a short watchdog, and the reset after it
// would then be the watchdog's, not the one announced (on an RP2350: a printer killed without its shutdown left the
// block armed, and a 500 ms watchdog turned the boot ROM's FLASH_UPDATE reboot of an A/B update into a NORMAL boot:
// the update was not taken). A feed restarts the watchdog's full timeout (Kvasir::Watchdog<Config>::feed, the application's
// reload), by design: the wait itself is bounded (~0.6 s by the counter; by counted polls longer only below the
// chip's fastest clock, above) and the reset follows it - a caller that leaves the reset to the watchdog (StopFeeding)
// gets it one timeout after announce() returns, inside the printer's pause it asked for (timeout + 1 s). One feed a
// poll: two feeds are at most one poll apart, microseconds against any watchdog's timeout.
//
// waitForPrinter() feeds it the same way. Its bound is the caller's: 3 s before a fatal reset (Panic.hpp's
// beforeFatalReset), and a watchdog shorter than that would bite inside the wait - the unannounced reset the wait is
// there to avoid. So nothing but its own bound ends this wait, and on a chip without the counter that is a count: each
// poll then pauses for a counted time (Detail::PollPause) that outweighs the poll itself, whose work is a multiple of
// what the ack wait's count assumes.

#include "kvasir/Common/Tags.hpp"
#include "kvasir/Health/HealthKey.hpp"   // AnnouncedResetKey: the watchdog's feed while the firmware waits
#include "kvasir/Port/Capabilities.hpp"
#include "kvasir/Port/Hooks.hpp"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <limits>
#include <type_traits>
#ifdef __arm__
    #include "core/InterruptMask.hpp"
#endif
#ifdef __arm__
    #include "cortex_common/Debug.hpp"   // Core::haltingDebug(): DHCSR through the core package's registers
    #include "cortex_common/Delay.hpp"   // Core::spinCycles(): the pause of a counted wait
#endif

/// A free-running microsecond counter, if the chip package has one (a weak definition there; chip_rp_common: the
/// TIMER's raw low word). Not defined: null, and announce() counts polls.
// Also declared in uc_log detail/LossLedger.hpp; the guard avoids gcc's -Wredundant-decls.
#ifndef KVASIR_ANNOUNCED_RESET_TIME_US_DECLARED
    #define KVASIR_ANNOUNCED_RESET_TIME_US_DECLARED
extern "C" [[gnu::weak]] std::uint32_t kvasir_announced_reset_time_us();
#endif

namespace Kvasir::AnnouncedReset {

/// The image's chip watchdog, fed while announce() and waitForPrinter() wait for the printer (the late-hook form,
/// kvasir/Port/Hooks.hpp): the application binds it next to the watchdog's alias,
///
///     template<>
///     struct Kvasir::AnnouncedReset::WatchdogFor<Kvasir::Tag::User> { using type = ::Watchdog; };
///
/// (`::Watchdog` or the alias's namespace: inside the specialisation a bare `Watchdog` finds Kvasir::Watchdog). Any
/// chip's `Kvasir::Watchdog<Config>`, gated or not (its front's feed(Health::AnnouncedResetKey)). Declared only: no
/// feed - an image without a watchdog waits as it did.
template<typename T, typename... Ts>
struct WatchdogFor;

/// The host's side (uc_log `printer/AnnouncedReset.hpp`) has the same numbers.
inline constexpr std::uint32_t magicValue = 0x5253'5441U;   // "ATSR" in memory: the block is there
inline constexpr std::uint32_t hostArmed  = 0x4D52'4148U;   // "HARM" in memory: a printer listens

struct Block {
    std::uint32_t magic;     // Magic, from the image
    std::uint32_t armed;     // hostArmed while a printer listens (written by the host)
    std::uint32_t request;   // {stay away in 100 ms (31:16), sequence (15:0, never 0)} - announce()
    std::uint32_t ack;       // = request once the host is off the chip (written by the host)
};

static_assert(sizeof(Block) == 16,
              "the host reads the block as four words");

enum class Outcome : std::uint8_t {
    notArmed,       // no printer listens: returned at once
    acknowledged,   // the printer is off the chip
    timedOut        // armed, but no ack within the bound (a printer that died, GDB, ...)
};

/// Loop counts, not time: announce() may run before the clocks are set up or with them broken.
struct Polls {
    std::uint32_t ack;     // polls of `ack` before giving up
    std::uint32_t grace;   // polls after the ack, for the host's JLINK_Close to finish
};

namespace Detail {
    // Each poll is at least a load, a compare, the counter update and a taken branch. On the
    // Cortex-M0+ that is >= 6 cycles (DDI0484C Table 3-1: LDR 2, CMP 1, ADDS/SUBS 1, B<cc> taken
    // 2); the Cortex-M33 can dual-issue some 16-bit pairs (100230 A1.4.1 "Limited dual-issue"), so
    // >= 2 is assumed there and on the Cortex-M4. The clock is the chip's ceiling, the hook
    // Register::CpuHzCeiling<Tag::User> (RP2040 200 MHz, RP2350 266 MHz, SAM D21 48 MHz, STM32F413
    // 100 MHz - each chip's chip/WaitBounds.hpp has its source). So the bound is at least the time
    // asked for at the fastest clock and longer below it: the ack wait is >= 0.5 s at the ceiling
    // (~0.75 s at 133 MHz on the RP2040 with 6-cycle polls, ~8 s at its 12 MHz XOSC before the PLL).
    // It is spent only when a printer armed the block in this boot and does not answer.
#ifdef __ARM_ARCH_6M__
    inline constexpr std::uint64_t minCyclesPerPoll = 6;
#else
    inline constexpr std::uint64_t minCyclesPerPoll = 2;
#endif

    // The chip's ceiling, looked up where Dep is known (a chip's specialisation may come after this header). On a
    // host (no chip) the primary's 0: no polls - a host has no printer to wait for.
    template<typename... Dep>
    constexpr std::uint64_t maxCoreHz() {
        constexpr std::uint64_t hz = Port::LateT<Register::CpuHzCeiling<Tag::User>, Dep...>::value;
#ifdef __arm__
        static_assert(hz > 0,
                      "AnnouncedReset counts its waits at the chip's fastest clock: no chip "
                      "package specialised "
                      "Kvasir::Register::CpuHzCeiling<Tag::User> (chip/WaitBounds.hpp) in this "
                      "translation unit");
#endif
        return hz;
    }

    // What the chip's counter counts: microseconds in 32 bits. The polls compare in this type: no 64-bit arithmetic in
    // the loops.
    using CounterUs = std::chrono::duration<std::uint32_t, std::micro>;

    // The longest wait, half the counter's range (35.8 min): the time gone by is known modulo that range (71.6 min), so
    // a poll that comes late still sees the end. A longer wait is cut to it, one below zero is none.
    inline constexpr CounterUs longestWait{1U << 31};

    constexpr CounterUs counterUs(std::chrono::microseconds t) {
        if(t <= std::chrono::microseconds::zero()) { return CounterUs::zero(); }
        if(t >= longestWait) { return longestWait; }
        return CounterUs{static_cast<std::uint32_t>(t.count())};
    }

    // The polls that take at least `t` at the chip's fastest clock, `cyclesPerPoll` each; more than 32 bits hold are
    // cut to that. The product fits 64 bits up to 8.5 GHz.
    template<typename... Dep>
    constexpr std::uint32_t pollsFor(CounterUs     t,
                                     std::uint64_t cyclesPerPoll = minCyclesPerPoll) {
        std::uint64_t const cycles = maxCoreHz<Dep...>() * t.count() / 1'000'000;
        return static_cast<std::uint32_t>(
          std::min<std::uint64_t>((cycles + cyclesPerPoll - 1) / cyclesPerPoll,
                                  std::numeric_limits<std::uint32_t>::max()));
    }

    // The pause between two polls of waitForPrinterOn(), and the cycles it takes at least, which its count goes by. A
    // poll's own work (the block's words, the feed, the deadline: tens of cycles) is small against it, so the count is
    // near the time asked for: at the chip's fastest clock 1.5 times that on the Cortex-M0+ and 1.5 to 2.5 times on the
    // Cortex-M4, by what a turn of spinCycles() takes there against the two cycles it is counted with (SUBS 1 and a
    // taken B<cc> 2: DDI0484C Table 3-1; 1 and 1 + P, P 1 to 3: 100166 Table 3-1), and longer below that clock. 10 us
    // at 100 MHz: short against any watchdog and against the printer.
    struct PollPause {
#ifdef __arm__
        static constexpr std::uint32_t cycles = 1'000;

        [[gnu::always_inline]] static void spin() { Kvasir::Core::spinCycles<cycles>(); }
#else
        // the host, RISC-V: no pause, the poll as announce() counts it
        static constexpr std::uint32_t cycles = minCyclesPerPoll;

        static constexpr void spin() {}
#endif
    };

    // PRIMASK set for its lifetime, the previous value back at the end: the core's IrqGuard (core/InterruptMask.hpp).
    // Elsewhere (the host, RISC-V) nothing.
#ifdef __arm__
    using IrqMask = Kvasir::Core::IrqGuard;
#else
    struct IrqMask {
        IrqMask()                          = default;
        IrqMask(IrqMask const&)            = delete;
        IrqMask& operator=(IrqMask const&) = delete;
    };
#endif

    // No watchdog bound (WatchdogFor declared only): nothing to feed.
    struct NoFeed {
        static constexpr void feed() {}
    };

    // The bound watchdog's feed while the firmware waits for the printer: the one place an AnnouncedResetKey is made.
    template<typename Watchdog>
    struct FeedWatchdog {
        static_assert(
          requires(Health::AnnouncedResetKey key) { Watchdog::feed(key); },
          "AnnouncedReset::WatchdogFor<Tag::User>'s type is no chip watchdog: it has no "
          "feed(Health::AnnouncedResetKey) (Health/WatchdogFront.hpp)");

        static void feed() { Watchdog::feed(Health::AnnouncedResetKey{}); }
    };

    // The application's WatchdogFor, looked up where Dep is known; NoFeed where it bound none.
    template<typename... Dep>
    consteval auto feedFor() {
        using Hook = Port::LateT<WatchdogFor<Tag::User>, Dep...>;
        if constexpr(requires { typename Hook::type; }) {
            return std::type_identity<FeedWatchdog<typename Hook::type>>{};
        } else {
            return std::type_identity<NoFeed>{};
        }
    }

    template<typename... Dep>
    using FeedOf = typename decltype(feedFor<Dep...>())::type;

    // false only when the core can tell for certain that no debugger has halting debug enabled
    // (cortex_common/Debug.hpp's Core::haltingDebug() is `off`; `unknown` on the Cortex-M0+ and M4)
    inline bool haltingDebugMayBeEnabled() {
#ifdef __arm__
        return Kvasir::Core::haltingDebug() != Kvasir::Core::HaltingDebug::off;
#else
        return true;   // the host, RISC-V
#endif
    }
}   // namespace Detail

/// The same waits as time, for a chip with a running microsecond counter.
struct Waits {
    std::chrono::microseconds ack;
    std::chrono::microseconds grace;
};

inline constexpr Waits defaultWaits{std::chrono::milliseconds{500}, std::chrono::milliseconds{100}};

/// ~0.5 s for the ack, ~0.1 s of grace, at the chip's fastest clock (see Detail::minCyclesPerPoll).
template<typename... Dep>
constexpr Polls defaultPolls() {
    return {Detail::pollsFor<Dep...>(Detail::counterUs(defaultWaits.ack)),
            Detail::pollsFor<Dep...>(Detail::counterUs(defaultWaits.grace))};
}

namespace Detail {
    // A counter that has not moved for this long is taken as stopped (a timer whose tick is not set up).
    inline constexpr CounterUs stillFor{2'000};

    // The counter, read out of line: wherever a wait is inlined (announce() into a fatal end, in a debug build), the
    // call through the pointer stays in AnnouncedReset, where the static stack bound's SDK note names its one target
    // (cmake/tools/stack_bound_default.txt, kvasir_announced_reset_time_us).
    [[gnu::noinline]] inline std::uint32_t readCounter(std::uint32_t (*now)()) { return now(); }

    // One wait: `atMost` by the counter while it runs, else `polls` polls. A counter that has not moved after `still`
    // polls (stillFor at the fastest clock) is taken as stopped and the polls decide.
    struct Deadline {
        std::uint32_t (*now)();
        CounterUs     atMost;
        std::uint32_t polls;
        std::uint32_t still;
        std::uint32_t start{now != nullptr ? readCounter(now) : 0};
        std::uint32_t done{};
        bool          moving{};

        bool expired() {
            if(now != nullptr) {
                auto const elapsed
                  = readCounter(now) - start;   // modulo 2^32: a wrap of the counter is fine
                moving = moving || elapsed != 0;
                if(moving) { return CounterUs{elapsed} >= atMost; }
                if(done >= still) { now = nullptr; }   // stopped: count from here on
            }
            return done++ >= polls;
        }
    };
}   // namespace Detail

enum class Field : std::uint8_t { magic, armed, request, ack };

/// The `request` word: the sequence in bits 15:0 (never 0), the time the printer is asked to stay
/// off the chip in bits 31:16, in 100 ms units (0 = the printer's default; at most 6553.5 s).
using StayAwayUnits = std::chrono::duration<std::uint32_t, std::deci>;

constexpr std::uint32_t nextRequest(std::uint32_t             previous,
                                    std::chrono::milliseconds stayAway) {
    std::uint32_t sequence = (previous + 1U) & 0xFFFFU;
    if(sequence == 0) { sequence = 1; }
    constexpr StayAwayUnits most{0xFFFFU};
    auto const units = stayAway <= std::chrono::milliseconds::zero() ? StayAwayUnits::zero()
                     : stayAway >= most ? most
                                        : std::chrono::ceil<StayAwayUnits>(stayAway);
    return units.count() << 16 | sequence;
}

static_assert(nextRequest(0,
                          {})
              == 1);
static_assert(nextRequest(0xFFFF,
                          {})
              == 1);
static_assert(nextRequest(5,
                          std::chrono::milliseconds{9'400})
              == (94U << 16 | 6));
static_assert(nextRequest(1,
                          std::chrono::milliseconds{1})
              == (1U << 16 | 2));

/// The block's words through volatile accesses: what the firmware uses. A host test passes an
/// access of its own to announceVia() and plays the printer in it.
struct VolatileAccess {
    Block volatile& block;

    [[nodiscard]] std::uint32_t load(Field f) const {
        switch(f) {
        case Field::magic:   return block.magic;
        case Field::armed:   return block.armed;
        case Field::request: return block.request;
        case Field::ack:     return block.ack;
        }
        return 0;
    }

    void store(Field         f,
               std::uint32_t v) const {
        if(f == Field::request) { block.request = v; }   // the firmware writes nothing else
    }
};

/// The handshake. `debugEnabled` false: no debugger, return at once. Feed: the watchdog's feed (`static void feed()`),
/// once a poll of the waits - the bound one (WatchdogFor) by default, Detail::NoFeed where none is.
template<typename Access,
         typename Feed = Detail::FeedOf<Access>>
Outcome announceVia(Access const&             access,
                    bool                      debugEnabled,
                    Polls                     polls,
                    std::chrono::milliseconds stayAway = {},
                    std::uint32_t (*nowUs)()           = nullptr,
                    Waits waits                        = defaultWaits) {
    if(!debugEnabled || access.load(Field::magic) != magicValue
       || access.load(Field::armed) != hostArmed)
    {
        return Outcome::notArmed;
    }
    // Interrupts masked while it waits: a busy interrupt load would stretch the grace past the host's pause and the
    // reset would fall into the host's reconnect. PRIMASK is put back for a caller that goes on.
    [[maybe_unused]] Detail::IrqMask const masked{};
    std::uint32_t const request = nextRequest(access.load(Field::request), stayAway);
    access.store(Field::request, request);
    std::uint32_t const still = Detail::pollsFor<Access>(Detail::stillFor);
    for(Detail::Deadline ack{nowUs, Detail::counterUs(waits.ack), polls.ack, still};
        !ack.expired();)
    {
        // every poll: the watchdog never runs out while the reset waits for its announcement
        Feed::feed();
        if(access.load(Field::ack) == request) {
            // the host closes its session after the ack: let it finish before the reset
            for(Detail::Deadline grace{nowUs, Detail::counterUs(waits.grace), polls.grace, still};
                !grace.expired();)
            {
                Feed::feed();
                // a volatile read per pass, so the loop is not optimised away
                if(access.load(Field::magic) != magicValue) { break; }
            }
            return Outcome::acknowledged;
        }
    }
    return Outcome::timedOut;
}

template<typename... Dummy>
    requires(sizeof...(Dummy) == 0)
inline Outcome announceOn(Block volatile&           block,
                          bool                      debugEnabled,
                          Polls                     polls,
                          std::chrono::milliseconds stayAway = {}) {
    // the feed named through Dummy, as announce(): a call that depends on nothing of the template would look the binding
    // up where this header is read, before any image's WatchdogFor - and keep that answer (no feed) for the whole unit
    return announceVia<VolatileAccess, Detail::FeedOf<Dummy...>>(VolatileAccess{block},
                                                                 debugEnabled,
                                                                 polls,
                                                                 stayAway);
}

inline bool printerListeningOn(Block const volatile& block) {
    return block.magic == magicValue && block.armed == hostArmed;
}

// Timed by the microsecond counter while it runs (as announce()'s waits), else counted polls, each with a Pause: a poll
// of this loop alone costs many times Detail::minCyclesPerPoll (measured on an RP2040 sanitize image at 125 MHz: a 3 s
// count of bare polls took ~23 s). The bound watchdog is fed once a poll, as in announceVia(): it would bite inside a
// wait longer than its timeout, and that reset is announced to nobody.
template<typename Pause = Detail::PollPause,
         typename... Dep>
inline bool waitForPrinterOn(Block const volatile&     block,
                             std::chrono::microseconds atMost,
                             std::uint32_t (*nowUs)() = nullptr) {
    Detail::CounterUs const bound = Detail::counterUs(atMost);
    for(Detail::Deadline d{nowUs,
                           bound,
                           Detail::pollsFor<Dep...>(bound, Pause::cycles),
                           Detail::pollsFor<Dep...>(Detail::stillFor, Pause::cycles)};
        !d.expired();)
    {
        Detail::FeedOf<Dep...>::feed();
        if(printerListeningOn(block)) { return true; }
        Pause::spin();
    }
    return printerListeningOn(block);
}

}   // namespace Kvasir::AnnouncedReset

// C linkage: the printer finds it in the map file by this plain name. Inline: one copy however many
// translation units include this.
extern "C" {
inline constinit Kvasir::AnnouncedReset::Block volatile kvasir_announced_reset{
  Kvasir::AnnouncedReset::magicValue,
  0,
  0,
  0};
}

namespace Kvasir::AnnouncedReset {

/// Call right before a reset the firmware does to itself (watchdog, boot ROM reboot): with a log
/// printer attached it waits until the printer is off the chip (or ~0.5 s), without one it returns
/// at once. Then reset without delay - or, for a reset that comes later (a watchdog left to run
/// out), pass how long from now the printer must stay away: the time to the reset plus a margin
/// for the boot after it. (A template only so that the chip's CpuHzCeiling is looked up late.)
template<typename... Dummy>
    requires(sizeof...(Dummy) == 0)
inline Outcome announce([[maybe_unused]] std::chrono::milliseconds stayAway = {}) {
#ifdef USE_UC_LOG
    return announceVia<VolatileAccess, Detail::FeedOf<Dummy...>>(
      VolatileAccess{kvasir_announced_reset},
      Detail::haltingDebugMayBeEnabled(),
      defaultPolls<Dummy...>(),
      stayAway,
      &kvasir_announced_reset_time_us);
#else
    return Outcome::notArmed;
#endif
}

/// A printer has armed the block in this boot (it listens for announcements).
inline bool printerListening() {
#ifdef USE_UC_LOG
    return printerListeningOn(kvasir_announced_reset);
#else
    return false;
#endif
}

/// Waits until a printer arms the block, `atMost` (by the chip's microsecond counter where it has one, cut to half its
/// range, 35.8 min; else counted, 1.5 to 2.5 times as long at the chip's fastest clock and longer below it:
/// Detail::PollPause), the bound watchdog (WatchdogFor) fed meanwhile; true if one did. For a firmware
/// that resets itself again soon after a reset it announced: the printer is away for its pause
/// and then reconnects, and a reset that falls into that reconnect is not announced - on the
/// RP2040 that is the Rescue DP case. Call it at the start of such a boot when the boot before
/// had a printer listening (keep that in .noInit), and only then set off the next reset.
template<typename... Dummy>
    requires(sizeof...(Dummy) == 0)
inline bool waitForPrinter([[maybe_unused]] std::chrono::microseconds atMost) {
#ifdef USE_UC_LOG
    return waitForPrinterOn<Detail::PollPause, Dummy...>(kvasir_announced_reset,
                                                         atMost,
                                                         &kvasir_announced_reset_time_us);
#else
    return false;
#endif
}

}   // namespace Kvasir::AnnouncedReset
