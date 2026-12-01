# 📚 HqCatalog — Catalogador Inteligente de HQs com Streamlit, Gemini e Firebase Storage

Aplicativo web completo em Python para catalogar, gerenciar e explorar coleções físicas de quadrinhos (HQs, graphic novels, mangás, encadernados e gibis) com tema **Escuro Editorial**, armazenamento de imagens em **WebP no Firebase Storage**, banco na nuvem via **Turso Cloud** e recursos de inteligência artificial com os modelos **Gemini** (`google-genai`).

---

## 🚀 Recursos & Superpoderes de IA Inclusos

1. 📸 **Visão Computacional & Leitura de Lombadas:** Identifica múltiplos quadrinhos em fotos de prateleiras extraindo título canônico, edição, editora, gênero, autores e sinopse.
2. 👥 **Sessão Personagens (Descoberta, Busca Híbrida & CRUD):**
   - Extrai personagens a partir das HQs do seu acervo sob demanda (com economia de tokens e `thinking_budget=0`).
   - **Busca híbrida na internet:** consulta primeiro a **Wikipédia (API + Infobox, 0 tokens de IA)** e usa **Google Search Grounding + Gemini** como fallback para graphic novels e obras autorais.
   - **Geração manual de imagem de IA** com seletor de estilo visual, salva em WebP na pasta `personagens/` do Firebase Storage.
   - Listagem filtrável e **CRUD completo** (com remoção automática da imagem no Firebase Storage ao excluir).
3. 📝 **Sessão Sinopse (Identificação via Google/IA & CRUD):**
   - Seleciona uma **HQ do Acervo** (priorizando HQs *Em Leitura*) e busca automaticamente os dados editoriais da edição via **Gemini + Google Search Grounding ("Modo IA")**.
   - Retorna ficha estruturada em layout *Escuro Editorial*: introdução editorial, sinopse, créditos (roteiro/arte), publicação original, especificações técnicas (formato, lombada/capa, páginas, classificação indicativa, ISBN), preço de capa, disponibilidade e fontes consultadas.
   - Cache automático no banco (`sinopses_hqs`, 0 tokens em consultas repetidas), checkbox opcional para copiar a sinopse para o campo **Resumo** da HQ no catálogo principal e **CRUD completo**.
4. 🏛️ **Curador Narrativo (Context Cache + Ilustrações):** Cruza clássicos filosóficos/literários com as HQs do acervo, gerando guias comentados, diálogos socráticos ancorados e ilustrações editoriais sob demanda com escolha de estilo (salvas na pasta `curador/` do Firebase Storage).
5. 🧭 **Guia de Ordem de Leitura & Cronologia de Sagas:** Mapeia a cronologia ideal para qualquer saga ou universo (Marvel, DC, Mangás, Vertigo) cruzando com o que você já possui na estante e apontando volumes faltantes.
6. 🔍 **Detetive de Coleção & DNA do Colecionador:** Analisa todo o acervo, define seu arquétipo de leitor, detecta volumes faltantes em coleções e gera recomendações cirúrgicas de próximas compras.
7. 🎙️ **Storyteller / Aquecimento de Leitura por Voz:** Cria uma recapitulação dramática e imersiva (*"Previously on..."*) com narração por voz (Web Speech API) antes de abrir as páginas de uma HQ.
8. 🧠 **Trivia & Quiz Interativo do seu Acervo:** Gera jogos de perguntas e respostas dinâmicos baseados exclusivamente nas tramas, autores e curiosidades das HQs presentes na sua estante.
9. 💬 **Curador Virtual & Assistente por Voz/Texto:** Responde dúvidas temáticas e indica leituras com base nos resumos do seu catálogo.
10. 🛒 **Radar de Preços & Lista de Desejos:** Pesquisa de preços em tempo real no Google Shopping via SerpApi e gerenciamento de lista de compras.
11. 💰 **Rastreador de Consumo & Créditos Gemini (R\$):** Intercepta automaticamente o `usage_metadata` das chamadas Gemini, calcula o custo estimado em Reais (com cotação configurável) e acompanha o saldo estimado restante direto na sidebar.

---

## 🛠️ Stack Utilizada
- **Python 3.13 / 3.14+**
- **Streamlit** (tema **Escuro Editorial** via `.streamlit/config.toml` + `ui_theme.py`, sidebar agrupada, `st.data_editor`, `st.popover`, `@st.dialog` e autenticação)
- **Turso Cloud / SQLite** (modo híbrido transparente com sincronização bidirecional)
- **Firebase Storage / Google Cloud Storage** (`google-cloud-storage` — imagens convertidas automaticamente para **WebP** e organizadas em `capas/`, `curador/` e `personagens/`)
- **Google GenAI SDK** (`gemini-3.8-flash`, `gemini-3.7-flash`, `gemini-3.1-pro-preview`, modelos de geração de imagem)
- **Web Speech API**, **Pandas**, **Pillow**, **BeautifulSoup4**, **SerpApi**

---

## 🚀 Como Instalar e Rodar

### 1. Instalar as Dependências
No terminal (PowerShell ou Command Prompt), navegue até a pasta do projeto e instale os pacotes:

```bash
cd HqCatalog
pip install -r requirements.txt
```

### 2. Configurar o Arquivo `.env`
Crie um arquivo `.env` baseado no `.env.example`:

```env
# Chave de API do Gemini (obtenha em https://aistudio.google.com)
GEMINI_API_KEY=sua_chave_aqui

# Credenciais de Acesso (Login)
APP_USERNAME=admin
APP_PASSWORD=sua_senha_segura

# (Opcional) Banco Turso Cloud (se não definido, usa SQLite local)
# TURSO_DATABASE_URL=libsql://seu-banco.turso.io
# TURSO_AUTH_TOKEN=seu_token_aqui

# (Opcional) Firebase Storage / Google Cloud Storage para imagens
# FIREBASE_STORAGE_BUCKET=seu-projeto.firebasestorage.app
# FIREBASE_CREDENTIALS_PATH=firebase-key.json

# (Opcional) Chave SerpApi para radar de preços Google Shopping
# SERPAPI_API_KEY=sua_chave_serpapi
```

> **Credenciais Padrão (Fallback):** Caso não defina no `.env`, o acesso inicial padrão é `admin` / `admin123`.

---

## 📱 Como Executar e Acessar pelo Celular na Rede Local

```bash
streamlit run app.py --server.address 0.0.0.0 --server.port 8501
```
*(Ou execute o arquivo `iniciar.bat` no Windows).*

---

## 📁 Estrutura dos Arquivos

```
HqCatalog/
│
├── app.py                        # Interface principal (Streamlit), sidebar agrupada e roteamento de páginas
├── ui_theme.py                   # Tema visual Escuro Editorial (tokens CSS, tipografia e componentes)
├── auth.py                       # Tela de login editorial e proteção de rotas
├── database.py                   # Camada de dados híbrida (Turso Cloud / SQLite) + CRUD de HQs, guias, personagens e sinopses
├── storage_service.py            # Upload/otimização WebP e remoção de imagens no Firebase Storage
├── gemini_service.py             # Integração com Google GenAI (Visão, Storyteller, Ordem de Leitura, DNA, Quiz, Chatbot)
├── gemini_usage_tracker.py       # Rastreador automático de tokens, custo estimado e saldo em R$
├── narrative_curator.py          # Motor do Curador Narrativo (Context Cache + ilustrações)
├── curador_narrativo_ui.py       # Interface da sessão Curador Narrativo
├── personagens_service.py        # Extração de personagens, busca híbrida (Wikipédia 0-token + Google/IA) e retratos IA
├── personagens_ui.py             # Interface da sessão Personagens (descoberta por HQ + CRUD completo)
├── sinopses_service.py           # Busca de sinopse, especificações, preço e disponibilidade de HQs via Google Search + IA
├── sinopses_ui.py                # Interface da sessão Sinopse (identificação por HQ, sync com resumo e CRUD completo)
├── migrar_imagens_firebase.py    # Script utilitário de migração de imagens Base64 para Firebase Storage
├── sincronizar_banco.py          # Sincronização bidirecional SQLite local <-> Turso Cloud
├── test_app.py                   # Suíte de testes unitários do app principal
├── test_curador_narrativo.py     # Testes unitários do Curador Narrativo
├── test_personagens.py           # Testes unitários da sessão Personagens
├── test_sinopses.py              # Testes unitários da sessão Sinopse
├── requirements.txt              # Dependências do projeto
├── .env.example                  # Modelo de configuração de variáveis de ambiente
└── README.md                     # Documentação e instruções de uso
```
