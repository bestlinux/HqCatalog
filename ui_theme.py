"""
Tema visual 'Escuro Editorial' do HqCatalog.
Centraliza tokens de cor, tipografia, estilização limpa da sidebar e espaçamentos
respeitando a estrutura nativa do Streamlit (sem hacks frágeis).
"""

import streamlit as st


EDITORIAL_DARK_CSS = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">

<style>
:root {
    --hq-bg: #0F1114;
    --hq-surface: #16191F;
    --hq-surface-hover: #1E222B;
    --hq-border: #252A34;
    --hq-text: #F3F1EC;
    --hq-muted: #A1A6B0;
    --hq-accent: #D9822B;
    --hq-accent-hover: #E59440;
    --hq-accent-soft: rgba(217, 130, 43, 0.14);
    --hq-font-display: "Space Grotesk", -apple-system, BlinkMacSystemFont, sans-serif;
    --hq-font-body: "Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, sans-serif;
}

/* Tipografia base e números tabulares */
html, body, [data-testid="stAppViewContainer"], [data-testid="stMarkdownContainer"] {
    font-family: var(--hq-font-body);
    color: var(--hq-text);
    font-variant-numeric: tabular-nums;
}

h1, h2, h3, [data-testid="stHeadingWithActionElements"] h1,
[data-testid="stHeadingWithActionElements"] h2,
[data-testid="stHeadingWithActionElements"] h3 {
    font-family: var(--hq-font-display) !important;
    letter-spacing: -0.025em;
    color: var(--hq-text);
}

/* Layout principal mais respirado */
.block-container {
    padding-top: 2rem !important;
    padding-bottom: 3rem !important;
}

/* Divisores sutis 1px */
hr {
    border-color: var(--hq-border) !important;
    margin: 1.25rem 0 !important;
}

/* Marca no topo da sidebar */
.hq-brand-wrap {
    padding: 0.15rem 0 0.35rem 0;
}
.hq-brand-title {
    font-family: var(--hq-font-display);
    font-size: 1.5rem;
    font-weight: 700;
    letter-spacing: -0.03em;
    color: var(--hq-text);
    line-height: 1.15;
    margin: 0;
}
.hq-brand-sub {
    font-size: 0.85rem;
    color: var(--hq-muted);
    margin: 0.2rem 0 0 0;
}

/* Títulos de seção na sidebar (sentence case, sem caixa alta gritante) */
.hq-nav-section {
    font-family: var(--hq-font-body);
    font-size: 0.82rem;
    font-weight: 600;
    color: var(--hq-muted);
    margin: 0.9rem 0 0.35rem 0.15rem;
}

/* Botões de navegação lateral: estilo lista limpa alinhada à esquerda */
section[data-testid="stSidebar"] {
    background-color: var(--hq-surface);
    border-right: 1px solid var(--hq-border);
}

section[data-testid="stSidebar"] div[class*="st-key-nav_btn_"] {
    margin-bottom: 0.18rem;
}

section[data-testid="stSidebar"] div[class*="st-key-nav_btn_"] button {
    justify-content: flex-start !important;
    text-align: left !important;
    padding: 0.48rem 0.75rem !important;
    min-height: 2.35rem !important;
    border-radius: 8px !important;
    font-size: 0.92rem !important;
    font-weight: 500 !important;
    transition: background-color 160ms cubic-bezier(0.22, 1, 0.36, 1),
                color 160ms cubic-bezier(0.22, 1, 0.36, 1),
                border-color 160ms cubic-bezier(0.22, 1, 0.36, 1);
}

/* Item inativo: sem borda pesada */
section[data-testid="stSidebar"] div[class*="st-key-nav_btn_"] button[kind="secondary"] {
    background-color: transparent !important;
    border: 1px solid transparent !important;
    color: var(--hq-text) !important;
}

section[data-testid="stSidebar"] div[class*="st-key-nav_btn_"] button[kind="secondary"]:hover {
    background-color: var(--hq-surface-hover) !important;
    border-color: var(--hq-border) !important;
}

/* Item ativo: destaque editorial âmbar sutil */
section[data-testid="stSidebar"] div[class*="st-key-nav_btn_"] button[kind="primary"] {
    background-color: var(--hq-accent-soft) !important;
    border: 1px solid rgba(217, 130, 43, 0.45) !important;
    color: #F6C38E !important;
    font-weight: 600 !important;
}

section[data-testid="stSidebar"] div[class*="st-key-nav_btn_"] button[kind="primary"]:hover {
    background-color: rgba(217, 130, 43, 0.22) !important;
}

/* Botões primários no conteúdo principal */
section.main button[kind="primary"],
[data-testid="stMain"] button[kind="primary"] {
    background-color: var(--hq-accent) !important;
    border-color: var(--hq-accent) !important;
    color: #0F1114 !important;
    font-weight: 600 !important;
    transition: background-color 160ms cubic-bezier(0.22, 1, 0.36, 1),
                border-color 160ms cubic-bezier(0.22, 1, 0.36, 1);
}

section.main button[kind="primary"]:hover,
[data-testid="stMain"] button[kind="primary"]:hover {
    background-color: var(--hq-accent-hover) !important;
    border-color: var(--hq-accent-hover) !important;
}

/* Containers com borda mais refinados */
[data-testid="stVerticalBlockBorderWrapper"] {
    border-color: var(--hq-border) !important;
    border-radius: 12px !important;
}

/* Grade de metadados tipográficos da Edição do Dia */
.hq-meta-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 0.75rem 1.25rem;
    margin: 0.75rem 0 1rem 0;
    padding: 0.85rem 0;
    border-top: 1px solid var(--hq-border);
    border-bottom: 1px solid var(--hq-border);
}
.hq-meta-label {
    font-size: 0.82rem;
    color: var(--hq-muted);
    margin: 0 0 0.15rem 0;
}
.hq-meta-value {
    font-size: 0.95rem;
    font-weight: 600;
    color: var(--hq-text);
    margin: 0;
    line-height: 1.3;
}
.hq-meta-value a {
    color: #F0AE67;
    text-decoration: none;
}
.hq-meta-value a:hover {
    text-decoration: underline;
}

/* Resumo editorial com barra lateral âmbar */
.hq-resumo-quote {
    border-left: 3px solid var(--hq-accent);
    padding: 0.35rem 0 0.35rem 1rem;
    margin: 0.5rem 0 1rem 0;
    color: #DEDBD4;
    font-size: 0.96rem;
    line-height: 1.65;
    max-width: 65ch;
}

/* Resumo compacto de status de nuvem na sidebar */
.hq-status-line {
    font-size: 0.82rem;
    color: var(--hq-muted);
    margin: 0.25rem 0 0.5rem 0;
    line-height: 1.45;
}
.hq-status-line strong {
    color: var(--hq-text);
    font-weight: 600;
}

/* Evita corte de texto em menus suspensos de filtro */
div[data-baseweb="select"] {
    min-width: 100% !important;
}
div[data-baseweb="select"] div {
    white-space: normal !important;
    text-overflow: unset !important;
}

/* Card de login editorial */
.hq-login-header {
    text-align: center;
    margin-bottom: 1.5rem;
}
.hq-login-brand {
    font-family: var(--hq-font-display);
    font-size: 2.15rem;
    font-weight: 700;
    letter-spacing: -0.03em;
    color: var(--hq-text);
    margin: 0 0 0.35rem 0;
}
.hq-login-sub {
    font-size: 0.95rem;
    color: var(--hq-muted);
    margin: 0;
}

/* Respeita preferência de movimento reduzido */
@media (prefers-reduced-motion: reduce) {
    * {
        transition-duration: 0.01ms !important;
        animation-duration: 0.01ms !important;
    }
}
</style>
"""


def aplicar_tema_editorial() -> None:
    """Injeta o CSS global do tema Escuro Editorial."""
    st.markdown(EDITORIAL_DARK_CSS, unsafe_allow_html=True)
