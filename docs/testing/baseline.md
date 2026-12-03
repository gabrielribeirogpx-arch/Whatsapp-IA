# Linha de base local de testes

Use uma cópia descartável do repositório, sem arquivos de configuração locais nem serviços de clientes. Os comandos abaixo partem da raiz do projeto em Linux x86_64 com Bash. O código de saída de cada suíte é o do executor. Guarde os relatórios fora do checkout e compare os identificadores de testes entre revisões.

## Backend

A matriz de referência usa CPython 3.11.18 e 3.12.16. Execute este bloco uma vez por interpretador, em terminais separados e com um ambiente virtual novo em cada execução. Ajuste `python3.12` para `python3.11` na segunda execução.

```bash
python3.12 -m venv ../wazza-tests-312
source ../wazza-tests-312/bin/activate
python --version
python -m pip install -r backend/tests/requirements-baseline.txt
python -m pip check
bash scripts/test-baseline.sh backend --junitxml="$PWD/../backend-312.xml"
```

Use também os sufixos `311` no diretório e no relatório da execução com Python 3.11. O arquivo de dependências de teste inclui os requisitos do backend e fixa as versões do ambiente de verificação. Ao atualizar dependências, reconstrua os dois ambientes vazios, rode `pip check` e compare coleta, falhas e skips por ID.

O perfil `backend` roda `backend/tests` em UTC com hash seed 0, SQLite em memória e Redis configurado para uma porta de loopback sem serviço. O pytest-socket limita as conexões de testes a loopback e sockets Unix. O script inicia os processos com um conjunto explícito de variáveis e usa o Python do ambiente virtual ativo. Integrações que exigem serviços reais precisam de um perfil de integração separado, com serviços descartáveis.

Rode também o perfil de calendário abaixo. Ele repete os testes do calendário nativo em um fuso com deslocamento em relação a UTC. Registre os dois resultados mesmo quando o primeiro comando retornar falha.

```bash
bash scripts/test-baseline.sh calendar-fuso --junitxml="$PWD/../calendar-sao-paulo.xml"
```

## Frontend

Use Node.js 24.22.3 e npm 11.19.1. O script pode ser chamado de outro diretório pelo caminho correspondente.

```bash
node --version
npm --version
(cd frontend && npm ci --ignore-scripts --no-audit --no-fund)
bash scripts/test-baseline.sh frontend
(cd frontend && npm test)
(cd frontend && env -i PATH="$PATH" NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=http://127.0.0.1:1 npm run lint)
(cd frontend && env -i PATH="$PATH" NEXT_TELEMETRY_DISABLED=1 NEXT_PUBLIC_API_URL=http://127.0.0.1:1 npm run build)
```

O perfil `frontend` descobre os arquivos `*.test.*` sob `tests/`, `app/` e `lib/`, além do teste de UUIDs na raiz do frontend. A transformação TypeScript do Node também carrega os módulos que usam propriedades declaradas no construtor. A saída TAP inclui testes individuais e arquivos que usam asserções de nível de módulo. O comando `npm test` continua oferecendo a seleção de testes do dashboard.

## PostgreSQL e migrations

O perfil SQLite acima verifica só os cenários compatíveis com ele. Para validar um upgrade, use PostgreSQL descartável da mesma versão do ambiente de referência e uma origem de schema identificada por revisão Alembic, com tabelas, índices, constraints e extensões documentados. Execute `python backend/migration_service.py` no ambiente de integração, registre revisão inicial, revisão final e saída, confira o schema e repita a chamada. O procedimento de release está em [Infraestrutura Railway](../infrastructure/railway.md).

Uma fixture que contém apenas os pré-requisitos de uma revisão demonstra esse trecho do upgrade. A validação do histórico completo exige uma origem comprovada e autorizada. Registre essa dependência na revisão antes de aprovar alterações de schema.
