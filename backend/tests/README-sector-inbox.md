# Piloto de filas humanas no Inbox

O recurso fica desligado por padrão. A base do PR é a leitura autenticada do Inbox (#1640).
O protocolo é o UUID do atendimento. Ele persiste em transferências e muda ao abrir
outro atendimento na mesma conversa depois de encerrar o anterior.

## Teste em ambiente isolado

Execute `bash scripts/test-baseline.sh backend -k 'sector_inbox or inbox_read_contract'`.
Esses contratos HTTP com SQLite verificam permissões, visibilidade, versões e replays.
Para testar concorrência, use PostgreSQL descartável. A migração
`20261230_inbox_sectors` acrescenta quatro tabelas sobre `20261212_dispatch_epoch`.
Aplique o upgrade em uma base de teste já compatível antes de iniciar os processos.
Não há classificação automática de conversas existentes.

Em uma instalação **exclusiva de teste**, sem canais reais, use
`WAZZA_DISPATCH_AUTHORITY=1`, `WAZZA_SEND_RECEIPTS=1` e `WAZZA_SECTOR_INBOX=1`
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

A tela é de triagem, leitura e atribuição com atualização manual. O envio por intenção
existente requer o responsável vinculado. O piloto bloqueia os comandos antigos de
envio e atribuição e os streams individuais de chat. Ainda faltam o compositor nesta
tela, gestão posterior dos vínculos, revisão das outras superfícies de acesso
(inclusive CRM, notificações e clientes móveis), roteamento automático, expediente
e validação de mídia e múltiplas linhas. Não ativar em ambiente compartilhado.
