# Contratos de compatibilidade de fluxos publicados

O corpus exercita leitura de versões publicadas, execução e chamadas que o Flow Builder faz ao salvar, publicar e simular. As fixtures têm conteúdo sintético. A entrada principal de regressão está em [test_published_flow_compatibility.py](../../backend/tests/test_published_flow_compatibility.py). Para instalar as dependências e comparar resultados por ID, seguir a [linha de base](baseline.md).

```bash
bash scripts/test-baseline.sh backend -k published_flow_compatibility
bash scripts/test-baseline.sh backend
bash scripts/test-baseline.sh frontend
```

## Publicação histórica e retomada

A [fixture de menu](../../backend/tests/fixtures/v2_published_choice_v1.json) é a saída do publicador do commit `40b65b3adc245fe7e6101f49c831444b96e6afce`, anterior à gravação de transições explícitas. Ela contém um nó de escolha, duas mensagens terminais e duas arestas com `sourceHandle`. A ordem dos elementos e o hash embutido são os da publicação original. Para conferir a procedência, passar os arrays `nodes` e `edges` da fixture a `FlowV2Publisher().publish(...)` naquele commit e comparar o objeto `snapshot` integral. [Publicador histórico](https://github.com/gabrielribeirogpx-arch/Whatsapp-IA/blob/40b65b3adc245fe7e6101f49c831444b96e6afce/backend/app/flow_v2/publisher.py#L48).

O teste grava essa revisão, envia o primeiro turno pelo seletor V2 e obtém uma sessão em espera. Em seguida publica um rascunho diferente, fecha a sessão SQLAlchemy e cria outro executor. Cada callback do teste fornece explicitamente o ID da publicação anterior e o identificador da opção. As duas opções devem retomar a mesma sessão, emitir a mensagem do respectivo destino e manter o JSON e o hash da revisão anterior. A vinculação da revisão pelo transporte de entrada é uma condição distinta deste teste.

## Superfície do editor

O teste HTTP usa as rotas do editor, com sessão de usuário sintética e permissões do papel owner. Persiste o rascunho por `PUT /api/flows/{id}`, publica por `POST /api/flows/{id}/publish`, salva uma edição diferente e consulta `GET /api/flows/{id}/published-snapshot`. A prévia em `POST /api/flows/{id}/simulate` deve ler o primeiro texto. Após a segunda publicação, uma nova prévia deve usar o texto novo e outro hash. O banco deve preservar o vínculo da primeira prévia com sua versão. O teste verificou as respostas de um nó de mensagem no simulador. Execução de nodes no worker e simulação pelo editor têm pontos de entrada distintos.

## Seleção e precedências

| Situação | Comportamento caracterizado | Cobertura |
|---|---|---|
| Fluxo vinculado ao atendimento | Em uma mensagem comum, o seletor tenta o vínculo ativo da conversa antes de procurar o fluxo publicado ativo do tenant. Um rascunho V2 inativo de prioridade superior não assume um atendimento V1. | Novo corpus e [fluxo ativo](../../backend/tests/test_flow_single_active_activation.py) |
| Identificador de runtime | O valor V2 explícito despacha para o worker V2. O seletor indica o caminho V1 nos casos antigos de runtime ausente ou desconhecido. | [Seletor](../../backend/tests/test_flow_runtime_selector.py) |
| Humano assume a conversa | O modo humano tem precedência sobre o vínculo visual e sobre a escolha entre V1 e V2. | Novo corpus |
| Texto, retorno interativo e reinício | Um identificador de opção é usado como chave de roteamento. A resposta interativa cujo título coincide com a palavra de reinício conserva a semântica de callback. | [Seletor e callbacks](../../backend/tests/test_flow_runtime_selector.py) |
| Resolução por gatilho | O resolvedor de gatilhos mantém regras de palavra-chave, pontuação, prioridade, valor legado e fluxo padrão. Esse resolvedor e a seleção do runtime têm responsabilidades diferentes. | [Resolução de fluxo](../../backend/tests/test_flow_resolution_service.py) |
| Espera temporizada | O job de delay registra a retomada e o worker existente continua a partir da sessão agendada. | [Eventos e retomada](../../backend/tests/test_flow_v2_sprint4_runtime.py) |

## Famílias e nomes persistidos

O [registro nativo](../../backend/app/flow_v2/node_registry.py) define os tipos de canvas que o publicador admite. O [registro dos executores](../../backend/app/flow_v2/node_executors.py) também atende aliases e nós internos. A disponibilidade no registro e o comportamento de cada configuração precisam de evidências diferentes.

| Família ou nome | Contrato acompanhado e teste de referência |
|---|---|
| `start` | Marcador de publicação. O dispatcher rejeita execução direta. O publicador aceita grafos anteriores com início explícito. [Publicação](../../backend/tests/test_flow_v2_publisher.py) |
| `message`, `media`, `cta_url` | Emissão de ações tipadas, texto, mídia e CTA, além de alias de execução `cta_link`. [Ações](../../backend/tests/test_flow_v2_sprint4_runtime.py) e [CTA terminal](../../backend/tests/test_flow_v2_core.py) |
| `choice`, `choice_dynamic`, `data_collection` | Escolha fixa por ID e aresta, escolha dinâmica com valor materializado e coleta que consome a próxima resposta. O publicador aceita as apresentações históricas de botões/lista. [Publicação](../../backend/tests/test_flow_v2_publisher.py), [escolhas](../../backend/tests/test_flow_v2_core.py) e [coleta](../../backend/tests/test_data_collection_auto_retry.py) |
| `condition`, `delay`, `action` | Roteamento por variável, checkpoint de delay e continuação das ações suportadas no cenário. [Execução e retomada](../../backend/tests/test_flow_v2_core.py) |
| `mcp_tool` | Uso do contexto da sessão e saída estruturada exposta aos nós seguintes com adaptador de teste. [Contrato MCP](../../backend/tests/test_runtime_v2_mcp_tool.py) |
| `ai_rag`, `ai_response` | Memória de turno e resposta usando provedor substituído no teste. [RAG](../../backend/tests/test_ai_rag_defaults.py) e [resposta](../../backend/tests/test_ai_response_node.py) |
| `ai_classification`, `ai_extraction`, `ai_summary` | A classificação fornece variável para condição. O novo corpus publica extração seguida de mensagem e verifica a interpolação de um campo do resultado. O resumo persiste a saída de acordo com a configuração. [Variáveis](../../backend/tests/test_runtime_v2_template_variables.py) e [resumo](../../backend/tests/test_ai_summary_node.py) |
| `ai_agent`, `ai_supervisor` | Seleção de ferramenta e decisão de roteamento nos cenários cobertos. [Agente](../../backend/tests/test_ai_agent_node.py) e [supervisor](../../backend/tests/test_ai_supervisor_node.py) |
| `ai_system` | A execução privada do grafo interno mantém um cursor sob o nó externo. `aisystem`, `ai_agent_system` e `intelligent_calendar` resolvem para a família de execução do sistema de IA. [Sistema](../../backend/tests/test_ai_system_node_executor.py) |
| `ai_dispatcher`, `ai_greeting`, `ai_calendar_agent`, `ai_safe_fallback` | Executores internos registrados. Há casos de escolha da saída para saudação, intenção de agenda e fallback. O inventário de registro não comprova execução com provedores reais. [Dispatcher](../../backend/tests/test_ai_dispatcher_runtime_v2.py) e [registro](../../backend/tests/test_flow_v2_executor_registry.py) |

## Contratos adjacentes e limites

- **Inbox.** O título legível da resposta de botão/lista e o identificador persistido têm usos distintos. [Apresentação na inbox](../../backend/tests/test_inbox_interactive_reply_presentation.py)
- **CRM.** Uma ação de fluxo cria ou atualiza o lead vinculado. Mover o lead para o estágio em que ele já está preserva a idempotência do registro de atividade. [Criação e atualização](../../backend/tests/test_lead_auto_service.py) e [pipeline](../../backend/tests/test_pipeline_move_lead.py)
- **Billing.** A criação do trial atribui plano e permissões. O teste de isolamento da extensão e expiração usa tenants sintéticos. [Trial](../../backend/tests/test_trial_service.py)
- **Marketplace.** O menu de escolha mantém o contrato após o ciclo de instalação da fixture. A leitura de instalações históricas aceita procedência desconhecida. [Menu](../../backend/tests/test_marketplace_real_assets.py) e [instalação](../../backend/tests/test_official_marketplace_provenance.py)

Os exemplos representam subconjuntos dos contratos. Para avaliar uma mudança futura, comparar resultados por ID, tratar as falhas de referência e incluir fixtures de outros formatos ou versões com procedência documentada. A reconstrução integral de PostgreSQL exige a origem de schema descrita na [linha de base](baseline.md).

## Respostas a menus do WhatsApp após republicação

O worker de envio reserva uma tentativa por sessão e apresentação do menu antes de chamar o provedor. Ao receber um ID de mensagem da Meta, registra a associação com a conta WhatsApp, o tenant, o contato, a conversa, o fluxo, a sessão, a revisão, o nó em espera e as opções realmente enviadas. O armazenamento usa a chave única já existente em `flow_v2_idempotency_keys`. Uma resposta de aceite do provedor permite identificar o menu; a entrega ao aparelho depende do canal.

O ingresso conserva a referência do menu em `messages[].context.id`. Ao clicar em uma opção, o cliente só avança se a referência e a opção corresponderem ao mesmo checkpoint ainda em espera. A validação usa a janela de inatividade de 30 minutos já definida para sessões de fluxo e também respeita o vencimento próprio de uma coleta. Uma conversa nova começa na publicação vigente.

Uma referência ausente ou desconhecida pode gerar uma nova apresentação do menu atual. O código renderiza diretamente o nó de escolha elegível. Numa coleta de dados já em espera, preserva o dado pendente e o timer. Para iniciar uma nova espera, exige uma escolha estática no ponto inicial da publicação. Se o início exigir uma operação, faltar uma opção disponível ou o atendimento estiver humano ou encerrado, o callback termina sem acionar o fluxo. Uma nova seleção é necessária para avançar. Um aviso de timeout após o POST deixa a tentativa com resultado desconhecido e impede o reenvio automático desse menu.

Para repetir com PostgreSQL ou SQLite descartável, usar dados sintéticos e Meta simulada. A suíte versionada usa o ambiente SQLite do PR01:

```bash
bash scripts/test-baseline.sh backend -k whatsapp_menu_receipts
```

**Implantação e reversão.** A verificação depende do conjunto de API, workers de entrada e workers de saída atualizado. Coordenar a atualização desses processos e a drenagem das filas para evitar versões mistas. Menus emitidos antes da adoção podem não ter uma referência recuperável. Para uma reversão, suspender o processamento de callbacks e reconciliar envios de resultado desconhecido antes de reativar consumidores antigos. O rollback do código dispensa alteração do schema. O registro de idempotência conserva identificadores técnicos e IDs de opções sujeitos à política de retenção da plataforma.
