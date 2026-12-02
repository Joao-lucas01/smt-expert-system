# SMT Analytics — Plataforma ACR

Análise de Causa Raiz para defeitos em linhas SMT (SPI e AOI).

[![CI](https://github.com/Kasaharany/service_smt_ia/actions/workflows/ci.yml/badge.svg)](https://github.com/Kasaharany/service_smt_ia/actions/workflows/ci.yml)

Sistema desenvolvido para diagnóstico automatizado e rastreamento de defeitos no processo de manufatura de montagem em superfície (SMT). A solução integra e correlaciona dados de inspeção de pasta de solda (**SPI**) e inspeção óptica automatizada (**AOI**), reduzindo o tempo de análise de causa raiz e mitigando retrabalhos em ambiente de produção industrial.

---

## Objetivo

Eliminar a análise manual reativa de falhas correlacionando desvios volumétricos/geométricos na impressão de solda (SPI) com os defeitos funcionais e estruturais detectados após o forno de refusão (AOI). O sistema gera diagnósticos determinísticos e reprodutíveis para ajustes imediatos na linha.

## Módulos da Plataforma

1. **Painel Executivo:** KPIs (FPY, PPM, falsos chamados), tendência diária, Pareto 80/20, top componentes ofensores e tabela auditável, com filtros por período, estação culpada, severidade, linha e placa. Dados reais do PostgreSQL (Neon).
2. **Ingestão e Diagnóstico:** ETL dos relatórios SAKI 3Si-LD2 (SPI) e Koh Young (AOI), prévia do motor determinístico R00–R09/R99 e gravação do lote com bloqueio de duplicidade (SHA-256).
3. **Assistente Técnico:** chat contínuo (Enter envia) ancorado nos manuais PDF cadastrados. Em modo automático, a pergunta é roteada ao equipamento citado; perguntas de continuação herdam o equipamento ativo da conversa. Manuais que cabem na janela do Gemini (até 350 mil caracteres) são enviados por inteiro; manuais maiores têm as páginas mais relevantes selecionadas. Se a API falhar, entra o Modo de Contingência Local.
4. **Parâmetros e Auditoria:** limites de processo do motor (administrador), lotes persistidos e trilha de auditoria.

## Arquitetura e Funcionamento (ciclo de Ciência de Dados)

1. **Coleta (ETL heterogêneo):** relatórios SPI (SAKI 3Si-LD2 ou genérico) e AOI (Koh Young KSmart2 ou genérico) em `.csv` ou `.xlsx`, com mapeamento automático de sinônimos de colunas (`Board_Barcode`→`Panel_Barcode`, `CRD`/`Component`→`RefDes`, `Volume_Pct`→`Volume_Percent`…) e importação da receita de cobertura AOI (`.xlsx` Koh Young).
2. **Limpeza:** tipagem, descarte de linhas sem chave, proteção contra CSV/Formula Injection, **agregação worst-case por pad** na SPI e **remoção de falsos chamados** (`Judgment = False Call`) na AOI. Cada lote gera um `ETLReport` e um SHA-256 do par SPI+AOI que bloqueia importação duplicada.
3. **Motor determinístico (causa raiz):** lista de decisão vetorizada com regras rastreáveis `R00`–`R09` e `R99` (padrão não coberto) (subdeposição, sobredeposição, altura crítica, Missing, Shift, Polarity, Tombstone, Bridge, Insufficient Solder com volume nominal), usando os limites da tabela `process_parameters`.
4. **Estatística/EDA:** First Pass Yield, NG PPM, False Call PPM, média e desvio padrão do volume SPI, Pareto 80/20 de causas e componentes, limites de controle por lote.
5. **Persistência:** PostgreSQL (Neon.tech) via SQLAlchemy 2.0 — lotes, diagnósticos, receitas, parâmetros, usuários, manuais e trilha de auditoria.
6. **Comunicação:** dashboard Streamlit e assistente técnico Gemini que roteia automaticamente a pergunta para o(s) manual(is) do equipamento citado e responde ancorado apenas nesses PDFs (temperatura 0.1).

## Tecnologias Utilizadas

* **Linguagem:** Python 3.11+
* **Dados:** Pandas, NumPy, openpyxl
* **Persistência:** PostgreSQL (Neon) + SQLAlchemy 2.0 + psycopg2
* **Interface / Dashboard:** Streamlit, Plotly
* **Assistente Contextual:** Google Gemini API (`google-genai`)
* **Qualidade:** `pytest`, `ruff`, `mypy`, CI via GitHub Actions

## Arquitetura em Camadas

```mermaid
flowchart TD
    subgraph UI["ui/ — Interface Streamlit"]
        Views["views.py"]
        Components["components.py"]
    end

    subgraph SVC["services/ — Casos de uso"]
        Batch["batch_service.py<br/>(ETL → motor → banco)"]
        History["history_service.py<br/>(analytics & séries temporais)"]
        Router["manual_router.py<br/>(catálogo + roteamento)"]
        LLM["llm_service.py<br/>(Gemini ancorado)"]
        Auth["auth_service.py"]
    end

    subgraph CORE["core/ — Regras de negócio puras"]
        Ingestion["ingestion.py"]
        Engine["engine.py"]
        Stats["statistics.py"]
        Contracts["contracts.py"]
    end

    subgraph DB["database/ — Persistência"]
        Repos["repositories.py"]
        Models["models.py"]
        Conn["connection.py"]
    end

    Views --> Batch & History & Router & LLM & Auth
    Batch --> Ingestion & Engine & Repos
    History --> Stats & Repos
    Router --> Repos
    Auth --> Repos
    Engine --> Stats & Contracts
    Repos --> Models
    Conn --> Models
```

A regra é: `ui/` nunca decide causa raiz, `core/` não conhece Streamlit nem banco, e só `database/` conhece SQL.

## Estrutura do Repositório

```text
├── app.py                      # Ponto de entrada Streamlit
├── config/settings.py          # Segredos (.env / st.secrets), DATABASE_URL, limites, modelo Gemini
├── core/
│   ├── contracts.py            # ETLReport, BatchStatistics, RuleOutcome
│   ├── ingestion.py            # Adaptadores SPI/AOI/receita, worst-case pad, falsos chamados
│   ├── engine.py               # SMTDeterministicEngine (regras R00–R09/R99, vetorizado)
│   └── statistics.py           # FPY, PPM, Pareto 80/20, limites de controle
├── database/
│   ├── models.py               # Tabelas ORM
│   ├── connection.py           # Engine (pool_pre_ping, pool_recycle=300) e sessões
│   └── repositories.py         # Bulk insert e consultas analíticas filtradas
├── services/
│   ├── auth_service.py         # Login PBKDF2-HMAC-SHA256 na tabela users
│   ├── batch_service.py        # Análise e gravação de lotes, parâmetros, receitas
│   ├── history_service.py      # KPIs do período, séries diárias, Pareto, SPI por lote
│   ├── manual_router.py        # Catálogo de manuais e roteamento pergunta → PDF
│   └── llm_service.py          # TechnicalManualAssistant (Gemini)
├── ui/                         # Interface Streamlit
├── manuals/                    # PDFs locais sincronizados com o catálogo
└── tests/                      # Suíte pytest (SQLite em memória)
```

## Como Executar

```bash
pip install -r requirements.txt
cp .env.example .env   # preencha DATABASE_URL (Neon), GEMINI_API_KEY e as contas-semente
streamlit run app.py
```

As tabelas são criadas automaticamente na primeira conexão. No **Streamlit Community Cloud**, cadastre `DATABASE_URL`, `GEMINI_API_KEY`, `ADMIN_1_NAME`/`ADMIN_1_PASSWORD` (e opcionalmente `GEMINI_MODEL`) em *Settings → Secrets*. Como o disco do Cloud é efêmero, manuais enviados pela interface têm os bytes guardados no banco.

## Testes e Qualidade

```bash
pip install -r requirements-dev.txt

ruff check .
mypy .
python -m pytest --cov --cov-report=term-missing
```

Os testes rodam sempre contra SQLite em memória (fixture `autouse` em `tests/conftest.py`), sem tocar o banco de produção. **217 testes** (incluindo fluxos de interface via `AppTest`), cobertura de 100% em `core/engine.py`, `core/statistics.py` e `services/llm_service.py` (com cliente Gemini simulado) e acima de 90% nos demais módulos de `core/`, `database/` e `services/`. Os quatro módulos, o login e o chat do assistente são exercitados com `streamlit.testing.v1.AppTest`.

## Limitações e Trabalhos Futuros

* **Validação com dados de campo:** os adaptadores seguem os layouts SAKI 3Si-LD2 e Koh Young KSmart2 descritos no projeto; variações de exportação de outras versões de firmware podem exigir novos sinônimos de coluna em `core/ingestion.py`.
* **Integração com máquinas:** a importação ainda é por upload; um conector automático (pasta de rede/SFTP ou SECS/GEM) pode reutilizar `services/batch_service.py` sem alterar o motor.
* **Migrações de schema:** as tabelas são criadas via `create_all`; mudanças futuras de schema devem adotar Alembic.
