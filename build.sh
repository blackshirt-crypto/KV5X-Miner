#!/usr/bin/env bash
# Builds kv5x-cli and checks that it hashes correctly.
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --target kv5x-cli --parallel "${JOBS:-$(nproc)}"

./build/kv5x-cli --self-test
cp build/kv5x-cli ./kv5x-cli.new && mv kv5x-cli.new kv5x-cli   # safe while an old copy is running

echo
echo "Done. Next: cp kv5x.config.example kv5x.config, edit it, then run: bash start.sh"
