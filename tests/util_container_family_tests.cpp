// Kvasir::StaticContainers: each member is the SDK container it names, and a template written over a container
// family fills and compares its members through it.
#include "kvasir/Util/ContainerFamily.hpp"
#include "test_harness.hpp"

#include <concepts>
#include <cstddef>
#include <cstdint>
#include <string_view>

namespace {
using C = Kvasir::StaticContainers;

static_assert(std::same_as<C::Vector<std::uint16_t,
                                     4>,
                           Kvasir::StaticVector<std::uint16_t,
                                                4>>);
static_assert(std::same_as<C::String<8>,
                           Kvasir::StaticString<8>>);
static_assert(std::same_as<C::Map<std::uint8_t,
                                  int,
                                  3>,
                           Kvasir::StaticMap<std::uint8_t,
                                             int,
                                             3>>);
static_assert(std::same_as<C::Set<std::uint8_t,
                                  3>,
                           Kvasir::StaticSet<std::uint8_t,
                                             3>>);

/// A message template over a family, the way a wire protocol is written.
template<typename Family>
struct Message {
    typename Family::template Vector<std::uint16_t, 4>  samples;
    typename Family::template String<8>                 name;
    typename Family::template Map<std::uint8_t, int, 3> counts;
    typename Family::template Set<std::uint8_t, 3>      seen;
};

// the capacity is the one the template states
static_assert(decltype(Message<C>{}.samples)::capacity() == 4);
static_assert(decltype(Message<C>{}.name)::capacity() == 8);

void usableThroughTheFamily() {
    Kvasir::Test::test("usableThroughTheFamily");
    Message<C> m{};
    m.samples.push_back(1);
    m.samples.push_back(2);
    m.name = std::string_view{"probe"};
    m.counts.insert_or_assign(std::uint8_t{7}, 3);
    m.seen.insert(std::uint8_t{7});
    CHECK_EQ(m.samples.size(), std::size_t{2});
    CHECK_EQ(m.samples[1], std::uint16_t{2});
    CHECK(std::string_view{m.name} == "probe");
    CHECK_EQ(m.counts.size(), std::size_t{1});
    CHECK(m.seen.contains(std::uint8_t{7}));
    m.samples.push_back(3);
    m.samples.push_back(4);
    CHECK(m.samples.full());
}
}   // namespace

int main() {
    usableThroughTheFamily();
    return Kvasir::Test::report();
}
