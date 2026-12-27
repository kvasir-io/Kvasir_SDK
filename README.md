# Kvasir SDK

Kvasir is a framework for firmware in C++26 on small ARM processors (Cortex-M0+, M4, M33). A program describes its
chip, pins, clocks and drivers as types, and the compiler works out the rest: the register writes, the dividers, the
start-up order. A pin that cannot do its job, two owners of one pin or a baud rate the clock cannot make is a compile
error that names it. What reaches the flash is small: there is no operating system, no heap unless you ask for one, and
the text of the log stays on the PC.

This repository is the part every chip shares. It needs a chip package next to it, and a firmware on top.

## A program

This blinks an LED on an RP2350 board and says so in the log. It is a whole `src/main.cpp` for the
[RP2350 template](https://github.com/kvasir-io/rp2350_template), whose `HWConfig.hpp` holds the pins and the clocks:

```cpp
#include "HWConfig.hpp"   // the chip, its clocks, the log and the pins; HW::Pin::led is GPIO25

#include <kvasir/Runtime/Standard.hpp>
#include <kvasir/StartUp/StartUp.hpp>
#include <kvasir/Util/Periodic.hpp>

using Clock = HW::SystickClock;

// Everything that has to be brought up. The reset handler, the init sequence and the vector table are made from it.
using Startup = Kvasir::Startup::Startup<HW::ClockSettings,
                                         Clock,
                                         HW::ComBackend,
                                         Kvasir::Runtime::Standard<Clock>,
                                         HW::PinConfig>;

int main() {
    Kvasir::Every<Clock> blink{std::chrono::milliseconds{500}};

    while(true) {
        if(blink.due()) {
            apply(toggle(HW::Pin::led{}));
            UC_LOG_I("blink, up for {}", Clock::now().time_since_epoch());
        }
        Startup::run<Kvasir::Hook::MainLoop>();   // the turn() of every entry that has one
    }
}

template struct Kvasir::Startup::Start<Startup>;
```

A Kvasir program has four parts:

1. **Pins** are types. A `PinConfig` lists the ones the program drives itself; a driver configures its own.
2. **Drivers** are class templates over a config struct of `static constexpr` members, checked at compile time.
3. **The Startup list** names everything that has to be brought up. The last line of the file turns it into the
   firmware.
4. **`main()`** is a loop that never waits. A driver that needs a turn of the loop has a `turn()`; an interrupt hands
   its data over through atomics and lock-free queues.

## Start

1. Take the template of your chip, [rp2350_template](https://github.com/kvasir-io/rp2350_template) or
   [rp2040_template](https://github.com/kvasir-io/rp2040_template). Its README sets up the tools, in a container or
   natively. The first configure fetches this SDK, the chip package and kvasir_devices when they are not next to it.
2. Build, flash, look at the log. You need a debug probe: a SEGGER J-Link with SEGGER's software on the PC, or, for an
   RP2350 only, a Kvasir debug probe (configure with `-DKVASIR_DEBUG_PROBE=usb`), which needs none of it. Without a
   probe the build's `.uf2` files go onto the board over USB, but there is no log then.

   ```bash
   cmake --build <build folder> --target flash_release_log   # build this variant and write it to the board
   cmake --build <build folder> --target log_release_log     # show its log
   ```

   The build folder is the one you made with the template's README. The template also has a `justfile` with short
   commands, for a build folder of its own; its README says how.
3. Read the examples: the repository `test_examples` has a small program for each part of the SDK, and its README starts
   with a path of eight.

Every firmware builds in four variants:

| Variant | For |
|---|---|
| `debug` | stepping through it: `-Og` |
| `release_log` | everyday work: the size of the release, with the log |
| `sanitize` | tests: `release_log` with the undefined-behaviour sanitizer |
| `release` | the product: no log |

When a program fails - an assertion, a fault, a smashed stack - it records what happened in RAM and restarts, and the
next boot's first log lines say how the run before ended. `tools/kvasir_bench.py crash` reads the record through the
probe.

## Where things are

| Repository | Holds |
|---|---|
| `Kvasir_SDK` (this one) | registers, Startup, runtime, utilities, the build |
| `chip_rp2040`, `chip_rp2350`, `chip_atsamd21`, `chip_atsamc21`, `chip_atsame51` | one chip each: its registers, clocks, linker script; the drivers of its peripherals are in `chip_rp_common` and `chip_atsam_common` |
| `core_cortex_m0plus`, `core_cortex_m4`, `core_cortex_m33` | the processor cores, part of each chip package |
| `kvasir_devices` | drivers for parts on I2C, SPI and 1-Wire, displays, the USB device, the network stack |

In this repository:

| Folder | Holds |
|---|---|
| [src/kvasir/Register](src/kvasir/Register/README.md) | `apply(set(...))`: typed access to registers |
| `src/kvasir/StartUp` | the Startup list, the reset handler, interrupts, the second core |
| [src/kvasir/Runtime](src/kvasir/Runtime/README.md) | panic, fault, boot report, boot guard, stack guard, settings in flash |
| `src/kvasir/Health` | the watchdog that is fed only while the program is healthy |
| [src/kvasir/Util](src/kvasir/Util/README.md) | containers without a heap, timers, CRC, config structs |
| `src/kvasir/Atomic`, `src/kvasir/Multicore` | queues between an interrupt and the loop, or between two cores |
| `src/kvasir/Test` | tests that run on the board |
| [src/kvasir/Hal](src/kvasir/Hal/README.md), [src/kvasir/Port](src/kvasir/Port/README.md) | what a chip package has to provide, and the names every chip shares |
| [uc_log](uc_log/README.md) | the log: the firmware's side and the printer on the PC |
| [svd_converter](svd_converter/README.md) | makes the register headers from the chip's SVD file |
| `cmake`, `linker` | the toolchain, the variants, the flash and log targets |
| `lib` | the C and C++ libraries for clang: llvm-libc, libc++, compiler-rt |
| `tools` | `kvasir_bench.py` (flash, log, look into a running board), `size_report.py`, the checks of the CI |

The tools: the latest clang with lld (or arm-none-eabi-gcc), CMake 3.28 or newer, Python 3.11 or newer.

## License

[MIT](LICENSE)
