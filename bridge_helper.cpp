#include <cstdint>
#include <cstring>
#include <type_traits>
#include "card_data.h"

#ifdef _WIN32
#define BRIDGE_EXPORT __declspec(dllexport)
#else
#define BRIDGE_EXPORT __attribute__((visibility("default")))
#endif

template <typename T>
static void assign_setcode(T& dst, uint64_t sc) {
    if constexpr (std::is_array_v<T>) {
        constexpr size_t N = sizeof(dst) / sizeof(dst[0]);
        for (size_t i = 0; i < 4 && i < N; ++i) {
            dst[i] = static_cast<std::remove_extent_t<T>>((sc >> (i * 16)) & 0xFFFFu);
        }
    } else {
        dst = static_cast<T>(sc);
    }
}

extern "C" BRIDGE_EXPORT void fill_card_data(
    card_data* d,
    uint32_t code,
    uint32_t alias,
    uint64_t setcode,
    uint32_t type,
    uint32_t level,
    uint32_t attribute,
    uint32_t race,
    int32_t attack,
    int32_t defense,
    uint32_t lscale,
    uint32_t rscale,
    uint32_t link_marker
) {
    if (!d) return;
    std::memset(d, 0, sizeof(card_data));
    d->code = code;
    d->alias = alias;
    assign_setcode(d->setcode, setcode);
    d->type = type;
    d->level = level;
    d->attribute = attribute;
    d->race = race;
    d->attack = attack;
    d->defense = defense;
    d->lscale = lscale;
    d->rscale = rscale;
    d->link_marker = link_marker;
}
