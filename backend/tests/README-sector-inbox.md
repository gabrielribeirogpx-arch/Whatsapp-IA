# Piloto de filas humanas no Inbox

O recurso fica desligado por padrão. A base do PR é a leitura autenticada do Inbox (#1640).
O protocolo é o UUID do atendimento. Ele persiste em transferências e muda ao abrir
outro atendimento na mesma conversa depois de encerrar o anterior.

## Teste em ambiente isolado

Execute `bash scripts/test-baseline.sh backend -k 'sector_inbox or inbox_read_contract'`.
Esses contratos HTTP com SQLite verificam permissões, visibilidade, versões e replays.
Para testar concorrência, use PostgreSQL descartável. A migração
`20261230_inbox_sectors` acrescenta quatro tabelas sobre `20261212_dispatch_epoch`.
A revisão seguinte, `20261231_sector_calendar`, acrescenta uma coluna opcional de
calendário e recusa removê-la se houver algum expediente configurado.
Aplique o upgrade em uma base de teste já compatível antes de iniciar os processos.
Não há classificação automática de conversas existentes.

Em uma instalação **exclusiva de teste**, sem canais reais, use
`WAZZA_DISPATCH_AUTHORITY=1`, `WAZZA_SEND_RECEIPTS=1`, `WAZZA_STATUS_RECEIPTS=1`, `WAZZA_INBOX_WAIT_RECOVERY=1` e `WAZZA_SECTOR_INBOX=1`
no backend e `NEXT_PUBLIC_SECTOR_INBOX=1` no build do painel.
As opções valem para toda a instalação. Não misture versões ou alterne para o cliente
antigo com atendimentos ativos. O retorno precisa reconhecer a revisão e conservar as
restrições de acesso. O downgrade recusa remover setores configurados.

1. Em `/dashboard/inbox`, um administrador cria setores com usuários ativos da mesma
   empresa. A triagem mostra até 100 conversas sem responsável e sem protocolo aberto.
   A abertura move a conversa para atendimento humano. O operador vê os nomes dos
   destinos da empresa e o conteúdo das filas em que tem vínculo.
2. Abra duas sessões de atendentes do mesmo setor. Ambas devem selecionar o mesmo
   protocolo e clicar em **Assumir atendimento** sem atualizar a segunda tela. Um
   comando deve vencer e o outro deve receber conflito. Atualize para conferir.
3. O responsável transfere para outro setor com motivo. O destino recebe a conversa
   sem responsável, no modo humano, e assume o mesmo protocolo. Confira a mensagem,
   o motivo, a ordem do histórico e a perda de acesso na origem ao atualizar.
4. Em outra empresa, use o mesmo número fictício. Confira que a fila e o histórico
   da primeira não aparecem. Um visualizador não pode operar a fila.
5. Encerrar preserva o modo humano e retorna a conversa à triagem. Uma nova abertura
   recebe outro protocolo. Operações com o protocolo anterior não alteram o novo.

## Contrato e limites

`GET /api/inbox/sectors` lista a fila por entrada. `POST /api/inbox/sectors` cria o setor
com `name` e `agents`. Cada comando em `POST /api/inbox/conversations/{id}/actions` leva
`operation_id` exclusivo por empresa, `kind`, `protocol` e `revision`. A abertura usa
`open`, protocolo nulo, revisão zero e `sector_id`. `claim` e `close` usam a versão
exibida. `transfer` também exige `sector_id` e `reason`. Repetir o mesmo comando
retorna o recibo original. O servidor serializa as mudanças na conversa e registra
o movimento na mesma transação. O histórico fica em `GET /api/inbox/tickets/{protocol}/history`.

## Resposta humana e troca de equipe

Somente o responsável ativo e vinculado pode responder. O navegador mantém na
sessão da aba o identificador da intenção, separado por agente, protocolo e revisão.
A intenção nasce antes do primeiro PUT. O texto da resposta não é salvo nesse
armazenamento. Um texto idêntico enviado de propósito recebe outro UUID.

- `PUT /api/conversations/{id}/outbound/{intent}` exige `protocol` e `revision` do
  atendimento atual e `message` para a primeira gravação. Clientes antigos sem a
  revisão são recusados. As rotas antigas de envio, atribuição e os streams
  individuais continuam indisponíveis durante o piloto.
- `GET /api/inbox/conversations/{id}/outbound/{intent}?protocol=...&revision=...`
  consulta a intenção do próprio agente sem publicar trabalho. Se a resposta
  se perder, recarregue a mesma aba e abra o protocolo. O painel consulta o
  resultado. Quando já há registro sem fila, **Retomar resposta** reutiliza o UUID.
  Se ainda não há registro confirmado, a retomada precisa do texto. Uma tentativa
  incerta exige conciliação e não permite reenvio automático.
- Em **Gerenciar vínculos**, a administração altera uma equipe por vez.
  `PUT /api/inbox/sectors/{id}/members` compara `expected` com a composição atual
  antes de aplicar `agents`. Pelo menos um agente elegível precisa permanecer.
  A revogação transfere os protocolos do agente de volta ao mesmo setor sem
  responsável e preserva o modo humano. O motivo fica no histórico.
- A tela visível consulta a fila a cada cinco segundos e ao recuperar foco.
  A autoridade é conferida no servidor. Antes de transportar, o worker confere
  a época do responsável, o vínculo e o papel ativo. Uma transmissão iniciada
  pode terminar. Se houver conflito, atualize a fila antes de repetir a transferência.

Para conferir o fluxo, empregue transporte local simulado. Interrompa a resposta
HTTP do primeiro PUT depois da gravação e confira um só registro e um POST no
simulador após recarregar. Teste separadamente a perda da confirmação do provedor.
A intenção deve permanecer em conciliação até confirmação correlacionada. Retire
um vínculo com entrega ainda aguardando na fila e confirme zero POST dessa intenção.

O piloto ainda exige revisão de outras superfícies de acesso (CRM, notificações e
clientes móveis), desligamento global de usuários com tickets pendentes, mídia,
múltiplas linhas e respostas automáticas fora do expediente. A atualização de tela depende de
conectividade e não apaga conteúdo já lido. Não ativar em ambiente compartilhado.

## Expediente consultivo e prévia

Na triagem, selecione o setor em **Gerenciar vínculos e expediente**. Configure
os dias, uma faixa diária no horário de Brasília, os feriados locais com ano,
os minutos por atendimento e o texto de ausência. Não há feriados predefinidos.
O setor permanece sem expediente configurado até a primeira gravação.
`PUT /api/inbox/sectors/{id}/calendar` exige administrador, empresa e revisão
atuais. A primeira revisão enviada é zero. Recarregue antes de editar se receber
conflito. O cadastro rejeita períodos que cruzam a meia-noite.

A posição considera apenas quem aguarda no setor, por instante de entrada e
protocolo. A estimativa de início considera uma vaga por vez, empregando os
minutos configurados para cada atendimento em curso e cada pessoa à frente.
A conta pula os períodos fechados e não mostra previsão além do horizonte de
366 dias. A estimativa não constitui prazo garantido nem bloqueia ação humana.

Para conferir, marque hoje como feriado. Recarregue e abra dois atendimentos de
teste. Confira a ordem, a estimativa e a prévia do texto com o protocolo. Esse
cálculo não publica trabalho, não cria mensagem, não agenda retomada e não
autoriza um template. A retomada em 24 horas fica pendente de uma fonte
verificável de consentimento, do instante de entrada do cliente na linha e do
template aprovado para a conta. O horário de uma gravação local e a disponibilidade
de um cadastro de contato não bastam.

## Consentimento no piloto

A revisão `20270101_sector_permission` cria um registro de sinais e referencia
a permissão no despacho existente. Não preenche consentimentos históricos.
Use `WAZZA_WEBHOOK_CAPTURE_MODE=hold` e o piloto setorial de forma uniforme na
API e nos workers. O ingresso direto deve passar pela captura assinada.
Importações alternativas que não gravam os sinais ficam fora do piloto.

No ambiente de teste, submeta textos sintéticos assinados pelo webhook da
empresa. Só um novo recibo de texto com origem, conta, número e timestamp
confirmados pode alimentar a janela. O limite é exclusivo em 24 horas.
O cliente concede cada finalidade separadamente com `AUTORIZO ATENDIMENTO`,
`AUTORIZO RETOMADA` ou `AUTORIZO PESQUISA`. Use `CANCELAR` seguido da finalidade
para revogá-la ou `SAIR` ou `STOP` para revogar todas. Em empate prevalece a
revogação. Uma saída sem horário confiável exige conciliação.

Teste uma resposta humana reservada antes da saída e executada pelo worker
após a saída. Mesmo que o contato autorize novamente, a autorização antiga
não pode ser reaproveitada. Uma chamada que já começou pode terminar.
A verificação é restrita ao envio humano protegido do piloto.

O painel mostra as últimas dez alterações e o vencimento. A prévia de ausência
é exibida apenas com janela aberta e atendimento autorizado. Depois do limite,
um consentimento distinto permite consultar o modelo de utilidade
`retomada_atendimento` em pt_BR, sem parâmetros, com identificador externo,
sincronização e aprovação locais na conta vinculada. A prévia não envia nem
comprova a aprovação em tempo real. Não há uso de dados de contato como
consentimento presumido. A validação institucional do texto, do registro de
aceite, da retenção e do catálogo externo continua pendente.

### Pesquisa de satisfação por protocolo

A revisão aditiva `20270102_sector_survey` depende de `20270101_sector_permission`.
Com a captura direta habilitada, use `AUTORIZO PESQUISA` antes do encerramento
pelo responsável. A pesquisa é registrada na transação do encerramento se
houver uma janela aberta e a autorização específica vigente. O Inbox
mostra uma prévia, sem disparar convite e sem devolver a conversa ao bot.

Pelo ingresso autenticado, envie `CSAT <protocolo> 5` e `NPS <protocolo> 10`
do mesmo contato e linha após o encerramento. O identificador é o UUID do
atendimento. A primeira nota válida de cada escala é definitiva. A autorização
deve ser a mesma da abertura da pesquisa. Comandos reconhecidos ficam no recibo
cifrado, inclusive em caso de nota inválida, sem alimentar o bot.
A resolução de tempo do provedor é de segundos. Uma resposta anterior à
marca de encerramento, inclusive no mesmo segundo truncado, pode ser recusada.

Na triagem, um gestor vinculado escolhe o setor e até 366 dias de encerramentos
em Brasília. Confira notas 5 e 2 no CSAT (50%) e 10 e 4 no NPS (0), com duas
respostas por métrica. Depois de `CANCELAR PESQUISA` pelo segundo contato,
repita a consulta. As métricas devem considerar apenas o primeiro protocolo.
A revogação exclui a participação dos indicadores sem excluir o registro.
O prazo de retenção, o convite institucional e a política de divulgação de
amostras pequenas ainda exigem definição antes da habilitação.

### Orientação institucional assistida

No piloto setorial, use a revisão 20270103_inbox_guidance após a de pesquisas.
Gestores com permissão de configurações administram a base e a curadoria.
As rotas /api/knowledge também passam a exigir essa permissão e sessão da
mesma empresa. Verifique integrações de upload e reindexação antes de liberar.

1. Abra a curadoria do Inbox e escolha um trecho de uma fonte pronta.
2. Cadastre a pergunta pública “Qual o horário de atendimento presencial?”
   e, se a fonte contiver a frase, selecione “O atendimento presencial
   funciona das 8h às 17h.” Confira a validade e publique após a revisão.
3. Assuma o protocolo, escolha a pergunta e confira o trecho, título, número,
   versão e validade. A sugestão não alimenta o campo de envio.
4. Retire a versão ou reindexe a fonte. A consulta seguinte deve se abster.
   Revise uma nova versão antes de reutilizar o conteúdo.

É uma modalidade extrativa do RAG textual. Só perguntas aprovadas com
correspondência normalizada podem obter resposta. Não há modelo generativo
ou busca livre neste caminho. As fontes ficam disponíveis para consulta
apenas mediante publicação explícita da pergunta e citação. Não habilita
outros consumidores automáticos do RAG. A curadoria valida a adequação
editorial e a ausência de dados pessoais. A detecção de termos é complementar.
Autor e revisor podem coincidir. A tela limita listas aos últimos 100 registros
e a trilha aos últimos 30 eventos consultáveis. A trilha guarda a impressão
da pergunta, não o texto livre. O corpus citado e os protocolos ainda exigem
política de retenção. A assistência só opera dentro do atendimento humano.
Casos individuais exigem autenticação pelo canal institucional e continuam
com o responsável, que pode transferi-los pela ação existente.

### Avisos por solicitação do atendente

A revisão `20270105_sector_notices` exige que API e RQ conheçam o mesmo esquema antes da ativação. O piloto começa desligado. Requer o Inbox por setor, autoridade de despacho, recibos de envio e de status, captura assinada em hold e `WAZZA_SECTOR_NOTICES=1`. A tela solicita um aviso por protocolo e finalidade. A ausência exige fila sem responsável e autorização de atendimento. O convite exige encerramento pelo operador e pesquisa elegível. Ambos exigem a janela aberta. A retomada exige responsável, janela encerrada e consentimento próprio. O único modelo suportado é retomada_atendimento, utilitário pt_BR sem variáveis e só com corpo, conferido no catálogo da conta antes de reservar e no worker.

GET consulta, POST solicita ou retoma o mesmo identificador por até dez minutos. A API não aceita texto, conta, telefone ou carimbo de consentimento do navegador. O worker consulta a origem novamente sob a guarda de despacho. Mudanças de responsável, autorização, conta ou conteúdo invalidam a intenção. Uma tentativa incerta aguarda conciliação positiva. A fila e o retorno HTTP do provedor não comprovam entrega. Desabilitar a flag impede novas operações e conserva as evidências. Conserve os consumidores compatíveis para tratar callbacks pendentes.

### Menu de seis setores

A migração `20270106_sector_menu` preserva versões publicadas e vincula o movimento à mensagem do contato e ao recibo autenticado. O operador precisa de vínculo com o setor atual para consultar o histórico inclusive se o menu for desativado.

O piloto de linha única requer `WAZZA_SECTOR_MENU=1`, o Inbox setorial e a captura direta protegida. Começa desativado. O gestor cadastra equipes, escolhe seis setores diferentes com atendentes ativos, define uma das opções como triagem humana, ativa e salva. Cada edição troca a versão dos códigos. O simulador usa a mesma resolução sem enfileirar nem criar protocolo.

Em uma fila sem responsável, o atendente pode solicitar o texto do menu pelo mesmo emissor de avisos, mediante autorização de atendimento e janela aberta. Cada protocolo admite uma solicitação de menu. A escolha é automática pela mensagem de texto autenticada, por exemplo `SETOR 1.2` para a segunda opção da primeira versão. A opção `SETOR HUMANO` e códigos inválidos ou de versões antigas vão para triagem. Fora do prefixo SETOR, o fluxo anterior continua. Não há envio automático de boas-vindas nem conversão de resposta interativa de outros fluxos.

A mesma escolha não muda a posição na fila. Mudança válida de setor conserva o protocolo e reinicia a espera no destino. Atribuição ou transferência humana têm prioridade. Carimbos ausentes, anteriores à publicação, com mais de dez minutos ou sem precedência temporal verificável ficam no histórico sem reatribuição. Sem equipe para a triagem, a conversa fica para gestão manual. O recebimento não implica consentimento para envios.

### Linhas oficiais no Inbox

Após a revisão 20270107_inbox_lines, WAZZA_INBOX_LINE_TENANTS seleciona uma lista explícita de UUIDs de empresas para um piloto de atendimento humano. Sem seleção o piloto fica desligado. Todos os processos da empresa selecionada precisam dos mesmos parâmetros, captura direta assinada, recibos e autoridade de despacho. Drene antes os trabalhos antigos. Não habilite com fluxos automáticos, campanhas, delays ou outros ingressos independentes.

O recibo assinado determina conexão, conta e número receptor. A conversa fica vinculada também ao telefone do contato. A linha identifica a fila na tela. Códigos textuais e IDs de lista ou botão SETOR usam o menu vigente. Demais textos ficam no histórico humano. IDs interativos não concedem consentimento. Eventos sem suporte ficam retidos para conciliação. Registros anteriores permanecem sem linha e não autorizam remessa no piloto. Requer retorno que conheça os vínculos e as proteções, inclusive para linhas desligadas. Não migrar histórico por semelhança de telefone.

O piloto não compartilha sessões do runtime pelo telefone do contato. Não há suporte automático multicanal V1/V2 nessa modalidade. Para o operador é obrigatório abrir o histórico pelo ID de conversa. Contato e empresa permanecem compartilhados no CRM.

### Medição mensal do Inbox

A revisão 20270108_contract_meter acrescenta rubricas, ordens de serviço, eventos e avisos. O piloto começa desligado. O titular de uma empresa explicitamente incluída em WAZZA_CONTRACT_TENANTS configura um contrato por rubrica e mês civil de Brasília. Aplicar a mesma configuração à API e aos consumidores. O primeiro período já iniciado com rubrica cadastrada mantém a exigência de cobertura nos períodos seguintes, inclusive se o worker perder a configuração. Ausência de rubrica ou saldo impede a tentativa de aviso ou a nova orientação tarifada. O retorno deve preservar essa guarda e os registros.

A referência da OS identifica uma autorização registrada pelo titular por mês e rubrica. Repetir a mesma OS não aumenta a cota novamente. A aplicação não autentica a OS em sistema externo. A unidade corresponde a um evento do tipo escolhido e o preço decimal em reais é informado pela empresa. Não há tarifa padrão.

- Meta. A tentativa de aviso, convite, retomada ou menu compromete a cota na mesma transação do registro pré-transporte. Somente entrega ou leitura correlacionada por callback autenticado entra na estimativa. Falhas em análise e incertezas continuam reservadas. A confirmação tardia pertence ao mês da tentativa.
- Orientação. Cada consulta inédita que resulta em trecho publicado e citado compromete uma unidade. Abstenções e repetições não consomem. A medição não representa tokens faturados por um modelo externo.
- Isentos. O painel conta separadamente mudanças por menu e respostas humanas com tentativa, por mês de registro. Essas ações não dependem do saldo de automação. O controle de plano preexistente continua independente.
- O painel do titular sinaliza 80% da cota comprometida. O registro persistente conserva a primeira passagem por esse patamar. Não há envio de e-mail. O CSV de até dez mil itens contém as operações das rubricas controladas, vínculos técnicos, situação e estimativa, sem textos de atendimento nem telefones de contato. O CSV não é uma fatura.

As APIs ficam em /api/inbox/contract. Consulte um mês com period=AAAA-MM-01. POST /rates fixa uma rubrica e POST /orders registra uma extensão autorizada. GET /events.csv exporta a conciliação. Não reutilizar esta medição parcial para campanhas ou integrações sem um contrato de evento próprio.

## P2 · Adaptador de demonstração para boletos

Este contrato local aceita somente referências sintéticas. Não existe conexão com o SIA,
banco emissor, WhatsApp ou sistema de pagamentos. Não inserir dados de pessoas.

- Em ambiente isolado aplique a revisão aditiva 20270109_sia_fixture após
  20270108_contract_meter. A rota do operador requer a fila setorial e as guardas
  de autoridade e recibos já habilitadas no laboratório. Desligar WAZZA_SIA_MODE
  retira o acesso sem excluir evidências. O downgrade recusa tabelas com dados.
- A opção explícita WAZZA_SIA_MODE=synthetic usa SIA_DEMO_DATA_KEY (Fernet exclusiva do
  laboratório, somente no processo) e SIA_DEMO_PROFILES (array JSON). Cada elemento
  exige tenant, contract, operators (lista não vazia de UUIDs autorizados), zone
  (fuso IANA das Américas), holidays (datas locais ISO) e columns (mapa das quatro
  chaves bill, holder, due e cents para os cabeçalhos escolhidos). delimiter aceita
  ponto e vírgula, vírgula ou tabulação. retention aceita de cinco a dez anos.
- No Inbox, abra Boletos, selecione o contrato, valide o CSV de teste e confirme o
  mesmo arquivo. Até 500 registros e 128 KiB, UTF-8. Use dois UUIDs v4 independentes
  por boleto e titular, data AAAA-MM-DD e centavos positivos. O identificador do titular
  deve ser estável entre contratos da empresa. Exemplo de geração **exclusivamente local**
  para colunas ref, subject, deadline e amount na ordem acima.

```python
from uuid import uuid4
print("ref;subject;deadline;amount")
print(f"{uuid4()};{uuid4()};2026-01-01;4200")
```

- O operador usa /api/sia-demo/contracts e /api/sia-demo/{contract}/report.
  O relatório exibe totais, até 100 referências internas recentes, estados e auditoria.
  O servidor compara os dados existentes e recusa conflitos ou arquivos parcialmente
  inválidos. O valor e o vencimento ficam cifrados. O histórico guarda eventos,
  contagens e identificadores internos, com prazo mínimo de cinco anos para UPDATE/DELETE
  comuns. Não existe expurgo automático, proteção contra administração privilegiada
  ou garantia de retenção do provedor de infraestrutura.
- O emissor de comprovações é uma fixture separada, sem endpoint de emissão. Após a
  autenticação simulada ela cria uma referência aleatória de 32 bytes em base64url sem
  padding. No Redis descartável grava por até 90 segundos a chave
  sia-demo:{source}:{sha256_hex_da_referencia} com JSON contendo source, action,
  tenant, contract, holder, bill e issued (segundos Unix UTC). A chamada
  POST /api/sia-demo/evidence/{action} exige a referência em Authorization Bearer
  e X-Tenant-ID correspondente. GETDEL impede reutilização. A fonte holder permite
  grant e withdraw para a finalidade específica de consulta e lembrete do contrato
  e view para um boleto após autorização vigente. Somente ledger confirma settled
  ou cancelled. Estados finais divergentes são recusados, sem movimentação financeira.
- Para o simulador, POST /api/sia-demo/{contract}/notice/reserve e depois simulate
  no mesmo prefixo, com handle do relatório e operation UUID v4 estável no JSON.
  O mesmo operador deve estar ativo e autorizado nos dois passos. A simulação requer
  boleto aberto e vencido, consentimento vigente, segunda a sexta exceto feriados
  configurados, das 08h às 20h locais com limite final exclusivo. Entre simulações
  do mesmo titular na empresa devem decorrer 168 horas completas. Uma revogação
  invalida a reserva anterior mesmo após nova adesão. O evento simulated registra
  somente uma decisão local sem entrega, débito ou tarefa de envio.
- Antes de integrar, homologar layout e versão, identificadores e escopos oficiais,
  moeda, fuso e calendário, autenticação do titular, finalidades do consentimento,
  origem assinada e códigos de conciliação, estornos, vencimentos, políticas de
  retenção, exclusão e recuperação. A prova temporária é um contrato de teste,
  insuficiente como autenticação institucional.

## Consulta opcional de linhas da mesma conta

WAZZA_PERSON_HISTORY_TENANTS contém UUIDs separados por vírgula e exige o piloto
multilinha. A visão do protocolo é optativa, só de leitura. Ela reúne os últimos
200 eventos do mesmo telefone normalizado na mesma empresa e WABA, apenas entre
conversas vinculadas a conexões oficiais ativas com protocolo aberto e setor
visível. O telefone é identidade do contato recebido e não prova de pessoa civil.
Não são inferidos vínculos com registros antigos. O atendimento selecionado,
janela, responsável, consentimento, envio e deduplicação continuam por linha.

Para simulação opcional, WAZZA_LINE_PREVIEW_FIXTURES é um objeto JSON indexado
por empresa, linha de origem e linha de destino, com valor ok ou low. Apenas
destinos presentes na visão autorizada entram na prévia. Escolher uma opção
mostra o destino e eventual aviso de qualidade sem acionar a Meta ou trocar o
remetente. O menu recebido continua usando o ID da opção para escolher o setor.

## Contrato anual no piloto de avisos

O proprietário autorizado no painel de consumo pode registrar o contrato por
POST /api/inbox/contract/annual. O corpo segue Plan em app/routers/annual_contract.py.
O início é o primeiro dia do mês corrente ou futuro de Brasília. Os itens têm
cotas independentes por 12 meses, preço decimal configurável e franquia mensal
por ID da linha oficial ativa. Cada ação é mapeada uma única vez pelo contrato.
Os exemplos de volumes de utilidade, marketing e serviço ficam nos testes.
Não há disparador de marketing novo nem classificação automática pela descrição.
Um contrato anual não pode coexistir com rubricas Meta mensais sobrepostas.
A partir da vigência, ação sem mapeamento ou sem renovação fica bloqueada.
O atendimento humano e as entradas continuam fora do limite de automação.

A reserva de capacidade ocorre no claim da tentativa, antes do transporte.
O saldo fica comprometido até conciliação. Uma tentativa pendente não demonstra
esgotamento da base nem libera a reserva. O aviso visual e o registro único
na caixa de saída aparecem aos 80% das unidades tarifadas, sem envio real.
Registrar uma OS explícita em /orders com tier reserve autoriza o saldo indicado
só depois da base efetivamente consumida, respeitando o teto total da reserva.
Exceder a reserva exige referência separada com tier addendum. A revogação por
/revoke encerra o saldo da referência sem reverter tentativas já iniciadas.
A validação documental da OS ou aditivo fica a cargo do gestor.

Somente um status delivered assinado e vinculado à tentativa pode liquidar uma
unidade. O contrato de demonstração exige timestamp coerente, pricing.category
igual ao item e pricing.billable booleano. Ausências e divergências seguem em
revisão, sem cobrança. Read pode preceder delivered sem duplicação. Gratuitas
e isentas usam a franquia mensal do item por linha em ordem de confirmação.
A competência é o mês da entrega em Brasília. Entregas fora da vigência exigem
revisão. O relatório mensal por GET /api/inbox/contract e o CSV /annual/events.csv
com period no primeiro dia do mês não emitem documento fiscal. IA é interna e
não gera repasse. O CSV é limitado a cem mil entregas. Faltam homologação dos
eventos e categorias oficiais, estado de faturamento externo e fluxo de revisão.

## Solicitações privadas com escopo limitado

A opção WAZZA_PRIVACY_RETENTION_YEARS recebe um mapa JSON de UUID da empresa
para anos de retenção da solicitação. Sem configuração a API recusa. Somente
o proprietário ativo com vínculo atual ao setor, protocolo aberto e conexão
oficial ativa pode operar. O piloto de linhas e suas guardas devem estar ativos.

- PUT /api/inbox/privacy/{operation} recebe um UUID v4 de operação no caminho
  e JSON com protocol e kind (export ou erasure). Reutilize a operação para
  consultar a mesma solicitação. GET no mesmo caminho traz estado e impedimentos.
- POST no sufixo /package prepara uma única vez, dentro de 15 minutos, um ZIP
  com manifest.json e history.json da conversa vinculada até o instante do
  pedido, inclusive histórico anterior na mesma conversa. Há limite de 5000 eventos
  e recusa após mudança de revisão. O servidor grava o digest e a contagem,
  sem reter outra cópia do ZIP. Uma resposta perdida exige nova solicitação.
  prepared registra geração, sem garantia de recebimento pelo solicitante.
- O pacote enumera IDs locais de eventos, origem, direção e horário. Não contém
  textos livres, contato, conteúdo de anexos, URLs ou credenciais. O modelo
  de mensagens não comprova presença ou ausência de mídia. O manifesto marca
  essa lacuna. O arquivo é privado e deve ser tratado como dado pessoal.
- POST no sufixo /cancel cancela a solicitação pendente. Eliminações ficam
  retidas até avaliação manual do atendimento e da retenção contratual. Não
  existe exclusão de dados nem liberação automática por tempo. A data indicada
  é a de revisão da solicitação, não a data de eliminação dos registros de origem.

Trata-se de uma API inicial de metadados sob demanda. Não cobre exportação
integral do tenant, atendimento ao titular, ateste jurídico ou política de
expurgo. Não há worker de eliminação, integração externa ou tela de gestão.

## Exportação do acervo sintético por empresa

A migração 20270112_tenant_export adiciona tabelas separadas. Não há ativação
por padrão. O teste exige WAZZA_EXPORT_SYNTHETIC com a empresa isolada,
WAZZA_EXPORT_KEY (Fernet efêmera do laboratório) no processo da API e do RQ,
além de autorização em inbox_export_grants para um proprietário ativo.
A permissão é global para a empresa e distinta da permissão de setor. Revogar
e emitir de novo requer uma nova revision UUID. A revisão antiga não dá acesso.

O adaptador de teste recebe uma projeção estrita de cada conjunto em DATASETS.
A fixture, em ambiente separado, aprova o hash dos bytes JSON canônicos de
cada registro sintético inspecionado em inbox_export_review, com a quantidade
de objetos por mensagem. A tabela inbox_export_objects recebe IDs, hashes
aprovados e bytes fictícios. Não existe API para aprovar conteúdo, ler caminhos
arbitrários, fazer download externo ou importar dados de infraestrutura.
Nunca aprovar automaticamente um acervo real. A autorização de conteúdo
e o índice de objetos de produção exigem integração independente.

- PUT /api/inbox/portability/{uuid4} registra pedido antes de acionar RQ.
  Repetir o mesmo PUT após dez segundos retoma um trabalho pendente. O worker
  usa uma única transação repeatable read com exclusão mútua por pedido.
  Nova tentativa após rollback usa um novo snapshot inteiro.
- GET na mesma rota informa estado. POST em /download exige o mesmo titular e
  concessão vigente, confere o hash e libera o ZIP uma única vez. Não há URL
  pública. released não comprova gravação pelo destinatário. Uma resposta
  perdida requer novo pedido. Prazo de quinze minutos desde a solicitação.
  A leitura após expiração e a rotina app.services.tenant_export.expire
  removem somente a cópia de distribuição cifrada. O agendamento dessa
  manutenção ainda não foi instalado.
- Os arquivos JSONL seguem o dicionário incluído. Escopo, hashes SHA-256,
  ausências e divergências constam em manifest.json. Um arquivo partial
  exige conciliação. A completude diz respeito somente às projeções
  autorizadas no snapshot. Limites de 25 mil linhas somadas, 500 objetos
  de até 2 MiB cada e 16 MiB descomprimidos. Excesso exige revisão.
- POST /api/inbox/portability/{uuid4}/simulate-erasure atua apenas sobre
  pedido retido em inbox_privacy_jobs. Exige outro proprietário autorizado,
  atendimento fechado, transferência informada, fim da retenção e ausência
  de impedimento em inbox_erasure_hold. Não altera o estado de retenção
  nem apaga o acervo. O cadastro dessas evidências é exclusivo da fixture.
