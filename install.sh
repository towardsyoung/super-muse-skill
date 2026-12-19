#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
SKILLS_ROOT="${HOME}/.agents/skills"
TARGET="${SKILLS_ROOT}/muse-media"

chmod +x "${REPO_DIR}/scripts/muse_media.py"
mkdir -p "${SKILLS_ROOT}"

if [ -L "${TARGET}" ]; then
  rm -f "${TARGET}"
elif [ -e "${TARGET}" ]; then
  echo "目标路径已存在且非软链: ${TARGET}" >&2
  echo "请先手动备份或移除后再运行本脚本。" >&2
  exit 1
fi

ln -s "${REPO_DIR}" "${TARGET}"
echo "已安装 Skill 软链: ${TARGET} -> ${REPO_DIR}"
echo "验证环境:"
python3 "${TARGET}/scripts/muse_media.py" doctor --pretty
