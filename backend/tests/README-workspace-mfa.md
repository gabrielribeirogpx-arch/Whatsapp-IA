# Segundo fator de sessões interativas

A revisão 20270104_workspace_mfa sucede 20270103_inbox_guidance. Não há
adesão automática. Todos os processos de autenticação precisam da mesma
MFA_ENCRYPTION_KEY Fernet independente em um gerenciador de segredos.
Sem a chave a inscrição falha fechada. Não inclua valores em builds, saídas
de testes ou documentação. Antes de ativar, validar custódia, restauração,
relógios, TLS e rotação. Uma troca direta da chave inviabiliza a leitura
dos fatores inscritos. Não iniciar um binário anterior com fatores ativos.

## Jornada de homologação com contas fictícias

1. Acesse Conta → Segurança → Gerenciar autenticação em duas etapas.
   Informe a senha e insira a chave manual em um autenticador compatível
   com TOTP de seis dígitos e 30 segundos. A inscrição expira em dez minutos
   e exige a mesma sessão, senha e o novo código para entrar em vigor.
2. Confira a rotação da sessão e guarde em cofre os oito códigos de uso único.
   A recuperação no login exige também a senha e encerra sessões anteriores.
   O banco guarda somente resumos SHA-256 dos códigos aleatórios de 128 bits.
   Não salve capturas de tela ou registros HTTP dessas operações.
3. Tente o login sem fator, com passo já utilizado, com um novo código
   e em duas requisições simultâneas usando o mesmo código de recuperação.
   Só uma das duas pode emitir sessão. Cinco falhas do fator na janela de
   15 minutos limitam a próxima tentativa. Os limites do login são adicionais.
4. Verifique a inscrição de todas as contas ativas antes de o titular exigir
   MFA na empresa. Com exigência ativa, uma conta ainda sem fator precisa
   concluir a inscrição em /mfa para usar as rotas protegidas pela política.
   A desativação individual é recusada. Tornar a exigência opcional mantém
   os fatores existentes. Desativar o próprio fator exige senha e código
   e revoga as sessões.
5. Em caso de extravio, use um código de recuperação no login e outro
   para iniciar a troca do autenticador. A confirmação emite novos códigos
   e invalida os anteriores. Se todos os meios de recuperação forem perdidos,
   não há redefinição administrativa nesta entrega.

As verificações se aplicam ao login de usuário, à sessão nas dependências
comuns de usuário e de empresa e à autenticação inicial de WebSocket.
Conexões abertas não são desconectadas por esta alteração. Clientes que
usam só cabeçalho da empresa ou streams sem Bearer podem ser recusados com
a política obrigatória. Validar esses clientes, integrações, rotas com
autenticação própria e o procedimento institucional de recuperação antes
de colocar a política em vigor. Não há alegação de cobertura universal.
