#!/bin/zsh
# Strip x86_64 (Intel) slices from every Mach-O in .venv so macOS (Tahoe+) won't
# warn that the Python process "includes a component that will not work with a
# future release of macOS".
#
# uv's standalone CPython is arm64-only, but some wheels still ship *universal2*
# binaries (notably protobuf's google/_upb/_message.abi3.so, pulled in via
# fast-flights). `uv sync` / reinstall re-extracts those, so re-run this after
# any dependency change. Idempotent: a no-op once everything is arm64-only.
set -u
ROOT="${0:A:h:h}"   # 仓库根目录(scripts 的上一级)
VENV="$ROOT/.venv"
LIPO=/usr/bin/lipo

[ -x "$LIPO" ] || { echo "arm64ify: lipo not found (install Command Line Tools); skipping" >&2; exit 0; }
[ -d "$VENV" ] || { echo "arm64ify: no .venv at $VENV; skipping" >&2; exit 0; }

find "$VENV" -type f \( -name '*.so' -o -name '*.dylib' \) 2>/dev/null | while IFS= read -r f; do
  archs=$("$LIPO" -archs "$f" 2>/dev/null) || continue
  case " $archs " in
    *" x86_64 "*)
      if "$LIPO" "$f" -thin arm64 -output "$f.arm64tmp" 2>/dev/null; then
        /bin/mv -f "$f.arm64tmp" "$f"
        echo "arm64ify: $f  ($archs -> arm64)"
      else
        /bin/rm -f "$f.arm64tmp"
      fi
      ;;
  esac
done
exit 0
