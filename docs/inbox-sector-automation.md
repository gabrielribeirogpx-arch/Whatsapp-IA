# Respostas institucionais em fila setorial

Piloto desativado por padrão. O código utiliza a recepção direta autenticada do Inbox, o recuperador textual existente, o publicador de Delay e o emissor protegido de avisos. O contato continua em atendimento humano. A automação não altera posse, não encerra protocolos e não executa ferramentas ou instruções de documentos.

## Configuração

Aplicar a revisão 20270114_inbox_auto sobre 20270113_campaign_demo em um banco de teste. Usar o mesmo código em API, Delay e RQ. Manter desligado se houver versões distintas. São necessárias as proteções de linha, menu, avisos, captura em hold, status, recibos e autoridade de despacho existentes. Sem WAZZA_SECTOR_AUTOMATION não há solicitação automática.

O valor do piloto é uma lista JSON com uma regra por empresa, conexão, conta, linha e setor. Usar os mesmos valores nos três processos. O exemplo tem identificadores fictícios.

```json
[{
  "tenant":"00000000-0000-4000-8000-000000000001",
  "provider":"00000000-0000-4000-8000-000000000002",
  "account":"lab-waba", "line":"lab-line",
  "sector":"00000000-0000-4000-8000-000000000003",
  "actor":"00000000-0000-4000-8000-000000000004",
  "guide":true, "away":true, "survey":true
}]
```

O delegado deve estar ativo, ser administrador ou dono da empresa e membro do setor. Só ações explicitamente verdadeiras são elegíveis. Para cobrança controlada, configurar limites para ai.guidance e meta.guide, meta.away e meta.survey pertinentes. Sob plano anual, mapear as ações correspondentes e manter o limite interno de orientação. A unidade de consulta é reservada na seleção válida, independentemente de entrega posterior. A unidade de transporte é controlada à parte.

## Operação

1. Em Curadoria institucional, revisar pergunta, trecho e título. Aprovar para contato apenas conteúdo público. Versões anteriores e publicações sem marcação ficam internas. Para mudar a finalidade, revisar e publicar nova versão.
2. Exigir AUTORIZO ATENDIMENTO no canal. O contato escolhe uma opção válida do menu. O aviso de ausência depende do calendário do setor. Uma reserva de ausência impede outra orientação no mesmo protocolo.
3. A primeira pergunta de texto elegível após a escolha pode receber uma citação literal com título, trecho e versão. Exige pergunta normalizada correspondente, fonte pronta, publicada, vigente, autorizada e recuperada pelo RAG. Só entra texto novo dos últimos dez minutos com ordenação de segundos inequívoca. Perguntas pessoais, sem fonte ou que exijam revisão ficam com a equipe. O agente vê o motivo na fila. Uma segunda pergunta não inicia outra automação nesse protocolo.
4. O convite depende de AUTORIZO PESQUISA, do encerramento pelo delegado e da disponibilidade da pesquisa. Nenhuma das três ações usa texto livre após 24 horas. A retomada por modelo aprovado continua separada.
5. Decisão, recibo e reserva são persistidos antes da publicação pelo Delay. A tarefa transporta apenas o ID da operação. Acompanhar inbox_auto_turns, inbox_notice_events e whatsapp_outbound_attempt. Uma decisão quoted é seleção, não entrega. O indicador de conciliação exige aguardar status correlacionado ou revisão humana. Não recolocar tentativas incertas na fila.

Para suspender, retirar a regra em toda a frota e impedir nova publicação durante a troca. Preservar o esquema e os registros. Uma chamada que já deixou o processo não pode ser cancelada. Não rearmar a regra com reservas anteriores ainda válidas sem revisão. Não usar downgrade com decisões gravadas. Este piloto não implementa conversa livre sobre arquivos enviados pelo contato.
