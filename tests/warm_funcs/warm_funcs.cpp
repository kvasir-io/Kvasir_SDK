// The image of test_warm_funcs.py: a hot function and what it calls - marked, not marked, rare, in the C library.
#include <kvasir/Util/attributes.hpp>
#ifdef NO_MARK
    #undef KVASIR_WARM_FUNC
    #define KVASIR_WARM_FUNC gnu::unused
#endif

using Size = decltype(sizeof(0));

extern "C" {
unsigned volatile sink;

[[gnu::noinline]] void* memcpy(void*       to,
                               void const* from,
                               Size        octets) {
    auto*       out = static_cast<char volatile*>(to);
    auto const* in  = static_cast<char const volatile*>(from);
    for(Size i = 0; i < octets; ++i) { out[i] = in[i]; }
    return to;
}

[[gnu::noinline]] void behindTheUnmarked() { sink = 1; }

[[gnu::noinline]] void nobodyMarked() {
    behindTheUnmarked();
    sink = 2;
}

[[gnu::noinline]] void calledByTheWarm() { sink = 3; }

[[gnu::noinline,
  gnu::cold]] void
rare() {
    sink = 4;
}

[[KVASIR_WARM_FUNC,
  gnu::noinline]] void
marked() {
    calledByTheWarm();
    sink = 5;
}

[[KVASIR_HOT_FUNC,
  gnu::noinline]] void
hot(char*       to,
    char const* from,
    Size        octets) {
    memcpy(to, from, octets);
    marked();
    nobodyMarked();
    if(sink == 7) { rare(); }
    sink = 6;
}

char out[16];
char in[16];

void entry() {
    hot(out, in, sink);
    while(true) { sink = 0; }
}
}
