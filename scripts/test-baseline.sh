#!/usr/bin/env bash
set -eu

root=$(cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"

# Start with test-only configuration even if the calling shell has service keys.
case "${1:-}" in
  backend|calendar-fuso)
    profile=$1
    shift
    suite=backend/tests
    timezone=UTC
    if [[ $profile == calendar-fuso ]]; then
      suite=backend/tests/test_wazza_native_calendar_provider.py
      timezone=America/Sao_Paulo
    fi
    exec env -i PATH="$PATH" TZ="$timezone" PYTHONHASHSEED=0 \
      PYTHONDONTWRITEBYTECODE=1 PYTHON_DOTENV_DISABLED=1 PYTHONPATH=backend:. \
      DATABASE_URL=sqlite+pysqlite:///:memory: REDIS_URL=redis://127.0.0.1:1/0 \
      python -m pytest "$suite" --allow-hosts=127.0.0.1,localhost,::1 \
      --allow-unix-socket -q "$@"
    ;;
  frontend)
    cd frontend
    exec env -i PATH="$PATH" TZ=UTC NEXT_PUBLIC_API_URL=http://127.0.0.1:1 \
      node --experimental-transform-types --test --test-reporter=tap \
      'tests/**/*.test.*' 'app/**/*.test.*' 'lib/**/*.test.*' test_template_graph_uses_real_uuids.ts
    ;;
  *)
    echo "Uso: $0 {backend [opções do pytest]|calendar-fuso [opções do pytest]|frontend}" >&2
    exit 2
    ;;
esac
