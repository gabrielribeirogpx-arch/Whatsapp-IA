# Agendamento de campanhas

A API grava UTC sem fuso na coluna existente e devolve o instante com Z. Para um valor ISO sem fuso, a API usa America/Sao_Paulo. A interface envia o instante do horário local com fuso explícito. Horários antigos ficam intactos.

Na criação pelo assistente, defer_schedule mantém o rascunho até o término da importação dos destinatários. O comando start valida o público e cria um identificador de geração no servidor. A alteração de uma campanha agendada exige pausa antes de editar e retomar. Uma tentativa antiga que chega depois da alteração não tem a geração vigente.

## Operação

- Use a mesma revisão na API e em todos os consumidores antes de aceitar novos jobs com a geração. Não volte a um consumidor que desconheça os novos argumentos com a fila ativa.
- A fila normal requer um worker RQ 1.16.2 com RQ_WITH_SCHEDULER=1. Só habilite depois de inventariar e isolar tarefas antigas e confirmar todas as filas que esse worker escuta. A mudança não liga essa opção.
- A API recusa o agendamento com 503 quando não encontra reserva vigente. A reserva pode sobreviver ao processo até expirar. Monitore também o atraso dos jobs.
- A pausa e o cancelamento evitam novas reservas de envio. Uma tentativa já marcada como sending pode concluir. Em caso de queda, sending e uncertain exigem conciliação antes de qualquer nova tentativa. Não repita um POST com resultado desconhecido.
- PostgreSQL e Redis não participam de uma transação distribuída. A geração protege contra jobs de uma alteração revertida. Uma perda do próprio Redis ou uma falha na publicação dos destinatários requer conferir a campanha e o histórico antes de retomar. Não há garantia de entrega pelo provedor.

## Verificação

Na raiz do repositório, execute `bash scripts/test-baseline.sh backend -k campaign_scheduling`.
Em ambiente isolado, exercite create, recipients/import, start, pause, PUT, resume e cancel em /api/whatsapp/campaigns com transporte fictício. Pare e reinicie o consumidor sem excluir locks. Verifique o horário UTC, os estados persistidos e o número de requisições no transporte. O resultado final de um job RQ, isoladamente, não comprova entrega.
