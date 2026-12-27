#pragma once

#include "kvasir/Util/StaticMap.hpp"
#include "kvasir/Util/StaticSet.hpp"
#include "kvasir/Util/StaticString.hpp"
#include "kvasir/Util/StaticVector.hpp"

#include <cstddef>

namespace Kvasir {

/// The SDK's fixed-capacity containers as one family, for message templates written over a container family
/// (`template<class C> struct Wire` naming `C::Vector<T, N>`, `C::String<N>`, ...): no heap, the capacity is the
/// bound the template states. A host instantiates the same template with its std family.
struct StaticContainers {
    template<typename T, std::size_t N>
    using Vector = StaticVector<T, N>;
    template<std::size_t N>
    using String = StaticString<N>;
    template<typename K, typename V, std::size_t N>
    using Map = StaticMap<K, V, N>;
    template<typename K, std::size_t N>
    using Set = StaticSet<K, N>;
};

}   // namespace Kvasir
