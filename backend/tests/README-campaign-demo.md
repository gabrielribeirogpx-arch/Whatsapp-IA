# Campanhas de documentos no laboratório

Este recorte depende da agenda de campanhas P0 e da cadeia de setores, consumo anual e SIA de demonstração. A migração 20270113_campaign_demo sucede 20270112_tenant_export. O downgrade recusa perda de evidências.

## Pré-requisitos do laboratório

Use apenas dados fictícios em PostgreSQL e Redis descartáveis. O piloto exige WAZZA_SIA_MODE e WAZZA_F_DEMO em synthetic, captura autenticada do Inbox por linha, autorização de envio, recibos de status, operador administrador ou proprietário no perfil SIA e medição no tenant. Reutilize as filas normais de campanha. Um worker precisa manter o scheduler RQ da fila normal. Use os mesmos perfis na API e nos workers.

O demonstrador pressupõe cadastro sintético, por mecanismo confiável de fixture, de cada PDF em sia_campaign_documents com hash SHA-256, boleto e titular, identidade verificada com vencimento, permissão de finalidade e protocolo ligado à linha. A associação não é aceita do CSV. A prova de permissão de titular do adaptador SIA continua obrigatória. O simulador só aceita o contrato de modelo descrito em app/services/campaign_demo.py, com status local e externo aprovados, sincronização recente e identificador externo fictício. O botão tem domínio reservado .invalid. Habilite a ação campaign_demo na rubrica anual utility de contrato identificado pelo UUID do perfil de teste. A OS habilita apenas as unidades autorizadas da reserva.

## Roteiro do operador

1. No Inbox de setores, abra Boletos · demonstração SIA, selecione o contrato e localize Campanha de documentos.
2. Selecione um CSV UTF-8 com ponto e vírgula. Mapeie três cabeçalhos distintos, por padrão ref, subject e pdf. Cada linha traz, nessa ordem padrão, UUID v4 de boleto, titular e documento. Escolha modelo, horário UTC, dias de intervalo e horário local. A prévia mostra datas locais e erros por linha. O envio do formulário apenas simula.
3. Confirme a mesma prévia. Repetir a confirmação com mesmo identificador e conteúdo busca os mesmos lotes. O registro individual usa identificador opaco e nunca encaminha o PDF ao adaptador real. Agende de uma a oito ocorrências e no máximo mil participações a partir de até 500 linhas. Dias não úteis após a primeira ocorrência são postergados. Horários e intervalo mínimo são reavaliados na execução.
4. Consulte a lista e exporte o JSON dos últimos 50 lotes. Operações pendentes podem ser reagendadas, retomadas ou canceladas por revisão. O estado de conciliação exclui a operação de nova tentativa. Uma segunda planilha pode substituir a lista de uma ocorrência ainda agendada pela API. Referências anteriores ficam como replaced.
5. Para testar degradação da linha, a fixture insere em sia_campaign_quality a sequência crescente observada por empresa, provedor e linha. O sistema testa na tentativa, pausa a campanha afetada e exige evidência posterior de recuperação e retomada pelo autor autorizado. Não há monitoramento externo nem liberação automática.

## Contrato HTTP

Prefixo /api/sia-demo/{contract}/campaigns. GET retorna modelos e relatório. POST /import/preview recebe series, template, csv, mapping, first com fuso, occurrences, days, opens e closes. POST /import/confirm exige o corpo anterior mais check. POST /{run}/cancel e /{run}/recover recebem revision. POST /{run}/reschedule recebe revision e first, com opção de csv e mapping. A reprogramação muda a geração da agenda. Replays antigos não alteram uma ocorrência substituída.

No teste integrado, o simulador registra aceitação por operação sem rede. A perda de confirmação é introduzida após o commit. Apenas um status assinado com escopo e referência correlacionados resolve essa pendência. Contabilização anual usa entrega comprovada com categoria e tarifação do simulador. O relatório deste piloto é separado das métricas legadas e não demonstra faturamento real.

Com as dependências da árvore combinada, rode a seleção abaixo.

```bash
bash scripts/test-baseline.sh backend -p no:cacheprovider --tb=short -k 'campaign_demo or campaign_scheduling or sector_permission or sector_notices or sia_fixture or tr_contract or contract_meter or inbox_lines or tenant_export'
```
