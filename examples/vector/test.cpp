#include "length.hpp"
#include <cassert>

int main() {
    assert(length(3., 4.) == 5.);
    assert(length(0., 0.) == 0.);
}
