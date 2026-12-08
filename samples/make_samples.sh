#!/usr/bin/env bash
# Regenerate the complete FW thin-archive sample set under samples/build.
#
# Produces:
#   build/main.o                         flagship entry
#   build/main_indirect.o                indirect-reference scenario entry
#   build/main_samename.o                same-basename scenario entry
#   build/main_missing.o                 missing-object negative entry
#   build/obj/...                        compiled C members (incl. d1/util.o
#                                        and d2/util.o, same basename)
#   build/lib/libfw_thin.a               flagship thin archive (mixed graph)
#   build/lib/lib_indirect_thin.a        indirect-reference thin archive
#   build/lib/lib_samename_thin.a        same-name/different-path thin archive
#   build/lib/libmissing_thin.a          thin index points at deleted ghost.o
#   build/lib/bad_magic.a                bad-magic negative fixture
#   build/lib/truncated_thin.a           truncated member-record fixture
#   build/lib/libbadobj_thin.a           thin member backed by non-ELF file
#   expected/*.out                       captured outputs of the original links
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC="$REPO_ROOT/samples/src"
TOOLS="$REPO_ROOT/samples/tools"
BUILD="$REPO_ROOT/samples/build"
EXPECTED="$REPO_ROOT/samples/expected"

CC_BIN="${CC:-gcc}"
AR_BIN="${AR:-ar}"

echo "==> toolchain: $($CC_BIN --version | head -1) / $($AR_BIN --version | head -1)"

rm -rf "$BUILD" "$EXPECTED"
mkdir -p "$BUILD/lib" \
         "$BUILD/obj/chain" \
         "$BUILD/obj/d1" \
         "$BUILD/obj/d2" \
         "$BUILD/obj/extra" \
         "$BUILD/obj/ghost" \
         "$BUILD/obj/bad" \
         "$EXPECTED"

compile() {
    local src="$1" out="$2"
    "$CC_BIN" -std=c11 -O0 -g -Wall -Wextra -c "$SRC/$src" -o "$BUILD/$out"
}

echo "==> compiling C objects"
compile main.c                 main.o
compile main_indirect.c         main_indirect.o
compile main_samename.c         main_samename.o
compile main_missing.c           main_missing.o
compile fw_indirect.c           obj/fw_indirect.o
compile chain_top.c             obj/chain/top.o
compile chain_mid.c             obj/chain/mid.o
compile chain_leaf.c            obj/chain/leaf.o
compile d1_util.c               obj/d1/util.o
compile d2_util.c               obj/d2/util.o
compile unused.c                obj/extra/unused.o
compile missing_ghost.c         obj/ghost/ghost.o

echo "==> creating GNU thin archives (member names are build-root relative)"
# Run inside BUILD so the stored thin member names match the paths the
# packager resolves against BUILD_ROOT.
(
    cd "$BUILD"
    "$AR_BIN" rcT lib/lib_indirect_thin.a \
        obj/chain/top.o \
        obj/extra/unused.o \
        obj/chain/leaf.o \
        obj/chain/mid.o

    "$AR_BIN" rcT lib/lib_samename_thin.a \
        obj/d2/util.o \
        obj/d1/util.o

    # Order deliberately interleaves the two same-basename objects, the
    # indirect chain, the hub and an unused member in the middle.
    "$AR_BIN" rcT lib/libfw_thin.a \
        obj/d2/util.o \
        obj/chain/leaf.o \
        obj/extra/unused.o \
        obj/d1/util.o \
        obj/chain/mid.o \
        obj/fw_indirect.o \
        obj/chain/top.o

    "$AR_BIN" rcT lib/libmissing_thin.a obj/ghost/ghost.o
)

# The missing-object scenario: the thin archive keeps its symbol index and
# header, but the backing object is gone.
rm -f "$BUILD/obj/ghost/ghost.o"

echo "==> crafting byte-level negative fixtures"
python3 "$TOOLS/make_negative_fixtures.py" --build-root "$BUILD"

echo "==> performing the ORIGINAL links and capturing expected output"
(
    cd "$BUILD"
    "$CC_BIN" main.o                lib/libfw_thin.a         -o fw_orig
    "$CC_BIN" main_indirect.o       lib/lib_indirect_thin.a  -o fw_indirect_orig
    "$CC_BIN" main_samename.o       lib/lib_samename_thin.a  -o fw_samename_orig
    "$CC_BIN" main.o                lib/libfw_thin.a         -o fw_trace_orig \
        -Wl,--trace 2> "$EXPECTED/fw_trace.txt"
)

"$BUILD/fw_orig"              > "$EXPECTED/fw.out"
"$BUILD/fw_indirect_orig"    > "$EXPECTED/indirect.out"
"$BUILD/fw_samename_orig"    > "$EXPECTED/samename.out"

echo "==> sample set ready"
echo "    expected/fw.out        : $(cat "$EXPECTED/fw.out")"
echo "    expected/indirect.out  : $(cat "$EXPECTED/indirect.out")"
echo "    expected/samename.out : $(cat "$EXPECTED/samename.out")"
echo "    thin archives:"
"$AR_BIN" t "$BUILD/lib/libfw_thin.a" | sed 's/^/      /'
