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
