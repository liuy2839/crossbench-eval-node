#!/usr/bin/env bash
set -euo pipefail

NODE_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
NODE_NAME="operator-crossbench-eval"
ARCH="$(uname -m)"

if [[ "$(uname -s)" != Linux ]]; then
  printf 'Build this Linux Node on the target Linux architecture (for example WSL Ubuntu or a Linux host).\n' >&2
  exit 1
fi
if [[ "${ARCH}" != "x86_64" ]]; then
  printf 'This release targets linux/x86_64; current architecture is %s. Update node.json or build on x86_64.\n' "${ARCH}" >&2
  exit 1
fi

PYTHON="${CROSSBENCH_NODE_PYTHON:-${NODE_ROOT}/.venv/bin/python}"
if [[ ! -x "${PYTHON}" ]]; then
  printf 'Missing Python interpreter: %s\n' "${PYTHON}" >&2
  printf 'Create the build environment first:\n' >&2
  printf '  python3 -m venv .venv\n' >&2
  printf '  .venv/bin/pip install -e ".[dora]" pyinstaller\n' >&2
  exit 1
fi
if ! "${PYTHON}" -I -c 'import PyInstaller, dora, forge_msgs, pyarrow, httpx, yaml' >/dev/null 2>&1; then
  printf 'Missing build/runtime dependencies for %s.\n' "${PYTHON}" >&2
  printf 'Install them with:\n' >&2
  printf '  %s -m pip install -e ".[dora]" pyinstaller\n' "${PYTHON}" >&2
  exit 1
fi

GLIBC_MAX="${CROSSBENCH_NODE_GLIBC_MAX:-2.35}"
if ! command -v objdump >/dev/null 2>&1; then
  printf 'objdump is required to verify the glibc compatibility ceiling (install binutils).\n' >&2
  exit 1
fi

VERSION="$("${PYTHON}" -I -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' "${NODE_ROOT}/pyproject.toml")"
OUT_ROOT="${CROSSBENCH_NODE_BUNDLE_OUTPUT_DIR:-${NODE_ROOT}/dist/release}"
mkdir -p "${OUT_ROOT}"
OUT_ROOT="$(cd -- "${OUT_ROOT}" && pwd)"
ARCHIVE="${OUT_ROOT}/${NODE_NAME}-${VERSION}-linux-${ARCH}.tar.gz"
if [[ -e "${ARCHIVE}" ]]; then
  printf 'Refusing to overwrite existing archive: %s\n' "${ARCHIVE}" >&2
  exit 1
fi

# Build in a clean intermediate directory; never include a development venv or secrets.
BUILD_ROOT="$(mktemp -d)"
trap 'rm -rf -- "${BUILD_ROOT}"' EXIT

"${PYTHON}" -m PyInstaller \
  --noconfirm --clean --onedir \
  --name "${NODE_NAME}" \
  --paths "${NODE_ROOT}/src" \
  --hidden-import crossbench_eval.dora.main \
  --hidden-import pyarrow \
  --collect-all dora \
  --collect-all forge_msgs \
  --distpath "${BUILD_ROOT}/dist" \
  --workpath "${BUILD_ROOT}/build" \
  --specpath "${BUILD_ROOT}" \
  "${NODE_ROOT}/scripts/entrypoint.py"

PACKAGE_ROOT="${BUILD_ROOT}/dist/${NODE_NAME}"
cp -R "${NODE_ROOT}/configs" "${PACKAGE_ROOT}/configs"
cp "${NODE_ROOT}/config.example.yaml" "${PACKAGE_ROOT}/config.example.yaml"
cp "${NODE_ROOT}/README.md" "${PACKAGE_ROOT}/README.md"
for extra in LICENSE NOTICE; do
  if [[ -f "${NODE_ROOT}/${extra}" ]]; then
    cp "${NODE_ROOT}/${extra}" "${PACKAGE_ROOT}/${extra}"
  fi
done
find "${PACKAGE_ROOT}/configs" -type d -name __pycache__ -prune -exec rm -rf {} +
find "${PACKAGE_ROOT}/configs" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
chmod 0755 "${PACKAGE_ROOT}/${NODE_NAME}"

# Enforce the maximum GLIBC symbol ceiling across every bundled ELF.
check_glibc_ceiling() {
  local root="$1"
  local ceiling="$2"
  local file file_max max_seen="0" max_file="" violations=0 elf_count=0
  while IFS= read -r -d '' file; do
    [[ "$(head -c 4 "${file}" | od -An -tx1 | tr -d ' \n')" == "7f454c46" ]] || continue
    elf_count=$((elf_count + 1))
    file_max="$(
      { objdump -T "${file}" 2>/dev/null || true; } \
        | grep -o 'GLIBC_[0-9][0-9.]*' | sed 's/^GLIBC_//' | sort -Vu | tail -1 || true
    )"
    [[ -n "${file_max}" ]] || continue
    if [[ "$(printf '%s\n%s\n' "${file_max}" "${max_seen}" | sort -V | tail -1)" == "${file_max}" ]]; then
      max_seen="${file_max}"
      max_file="${file#${root}/}"
    fi
    if [[ "$(printf '%s\n%s\n' "${file_max}" "${ceiling}" | sort -V | tail -1)" != "${ceiling}" ]]; then
      printf 'GLIBC_%s exceeds %s: %s\n' "${file_max}" "${ceiling}" "${file#${root}/}" >&2
      violations=$((violations + 1))
    fi
  done < <(find "${root}" -type f -print0)
  if (( violations > 0 )); then
    printf 'Bundle glibc compatibility check failed (%d violating ELF files).\n' "${violations}" >&2
    exit 1
  fi
  printf 'GLIBC check: max GLIBC_%s (limit GLIBC_%s) across %d ELF files (%s)\n' \
    "${max_seen}" "${ceiling}" "${elf_count}" "${max_file}"
}

check_glibc_ceiling "${PACKAGE_ROOT}" "${GLIBC_MAX}"

# Check the frozen executable outside the source tree without repo checkout or network.
(
  cd -- "${BUILD_ROOT}"
  "${PACKAGE_ROOT}/${NODE_NAME}" dora \
    --config "${PACKAGE_ROOT}/configs/crossbench.yaml" \
    --check-config
  CROSSBENCH_CONFIG="${PACKAGE_ROOT}/configs/crossbench.yaml" \
    "${PACKAGE_ROOT}/${NODE_NAME}" --bundle-selfcheck
)

STAGED_ARCHIVE="${BUILD_ROOT}/${NODE_NAME}.tar.gz"
tar -czf "${STAGED_ARCHIVE}" -C "${BUILD_ROOT}/dist" "${NODE_NAME}"
"${PYTHON}" "${NODE_ROOT}/scripts/verify_bundle.py" "${STAGED_ARCHIVE}"
mv -- "${STAGED_ARCHIVE}" "${ARCHIVE}"
(
  cd -- "${OUT_ROOT}"
  sha256sum "$(basename -- "${ARCHIVE}")" > "${ARCHIVE}.sha256"
)
printf 'Node archive: %s\nChecksum: %s\n' "${ARCHIVE}" "${ARCHIVE}.sha256"
