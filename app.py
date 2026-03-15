import asyncio
import base64
import os
from datetime import datetime, timezone

import pandas as pd
import requests
import streamlit as st
from dotenv import load_dotenv
from neo4j import GraphDatabase
from openinference.instrumentation.openai import OpenAIInstrumentor
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from requests.auth import HTTPBasicAuth

from graphiti_core import Graphiti
from graphiti_core.nodes import EpisodeType

load_dotenv(override=True)

# ─── Page Config ─────────────────────────────────────────────────────────────
st.set_page_config(
    page_title='Graphiti Knowledge Graph',
    layout='wide',
    initial_sidebar_state='expanded',
)

# ─── Theme-Aware CSS  ────────────────────────────────────────────────────────
# Uses Streamlit's own CSS variables so cards/badges adapt to both dark and light mode.
st.markdown(
    """
<style>
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
  html, body, [class*="css"] { font-family: 'Inter', sans-serif; }

  /* ── Fact cards ── */
  .fact-card {
    border-radius: 10px;
    padding: 12px 16px;
    margin-bottom: 10px;
    border: 1px solid rgba(128,128,128,0.25);
    background: rgba(128,128,128,0.06);
  }
  .fact-card.active  { border-left: 4px solid #38a169; }
  .fact-card.invalid { border-left: 4px solid #e53e3e; opacity: 0.85; }

  /* ── Badges ── */
  .badge {
    display: inline-block;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }
  .badge.active  { background: #c6f6d5; color: #22543d; }
  .badge.invalid { background: #fed7d7; color: #742a2a; }
  .badge.episode { background: #bee3f8; color: #2a4365; }

  /* ── Metric cards ── */
  .metric-card {
    border-radius: 10px;
    border: 1px solid rgba(128,128,128,0.25);
    background: rgba(128,128,128,0.06);
    padding: 18px 16px;
    text-align: center;
    margin-bottom: 4px;
  }
  .metric-card .val { font-size: 2rem; font-weight: 700; }
  .metric-card .lbl { font-size: 0.75rem; text-transform: uppercase;
                       letter-spacing: 0.06em; opacity: 0.65; margin-top: 2px; }
  .val-green  { color: #38a169; }
  .val-red    { color: #e53e3e; }
  .val-blue   { color: #3182ce; }
  .val-purple { color: #805ad5; }

  /* ── Timeline vertical line ── */
  .tl-wrap { border-left: 2px solid rgba(128,128,128,0.3);
             padding-left: 16px; margin-bottom: 10px; }

  /* ── Info / warn boxes — use blue/amber tones readable in both themes ── */
  .info-box {
    border-radius: 8px; padding: 12px 16px; margin: 8px 0;
    background: rgba(49,130,206,0.10); border: 1px solid rgba(49,130,206,0.35);
    font-size: 0.88rem;
  }
  .warn-box {
    border-radius: 8px; padding: 12px 16px; margin: 8px 0;
    background: rgba(236,153,75,0.12); border: 1px solid rgba(236,153,75,0.4);
    font-size: 0.88rem;
  }
</style>
""",
    unsafe_allow_html=True,
)


# ─── Tracing ─────────────────────────────────────────────────────────────────
@st.cache_resource
def setup_tracing():
    pk = os.environ.get('LANGFUSE_PUBLIC_KEY', '').strip().strip('"')
    sk = os.environ.get('LANGFUSE_SECRET_KEY', '').strip().strip('"')
    host = os.environ.get('LANGFUSE_BASE_URL', 'https://cloud.langfuse.com').strip().strip('"')
    if not pk or not sk:
        return None, None, None
    auth = base64.b64encode(f'{pk}:{sk}'.encode()).decode()
    provider = TracerProvider()
    otlp_exporter = OTLPSpanExporter(
        endpoint=f'{host}/api/public/otel/v1/traces',
        headers={'Authorization': f'Basic {auth}'},
    )
    provider.add_span_processor(SimpleSpanProcessor(otlp_exporter))
    trace.set_tracer_provider(provider)
    OpenAIInstrumentor().instrument()
    return trace.get_tracer('graphiti.ui'), pk, sk


tracer, _lf_pk, _lf_sk = setup_tracing()

# ─── Connection ──────────────────────────────────────────────────────────────
neo4j_uri = os.environ.get('NEO4J_URI') or 'bolt://localhost:7688'
neo4j_user = os.environ.get('NEO4J_USER') or 'neo4j'
neo4j_password = os.environ.get('NEO4J_PASSWORD') or 'password'

if 'OPENAI_API_KEY' not in os.environ:
    st.error('❌  OPENAI_API_KEY is not set. Please add it to your .env file.')
    st.stop()


@st.cache_resource
def get_graph_driver():
    return GraphDatabase.driver(neo4j_uri, auth=(neo4j_user, neo4j_password))


# ─── DB helpers ──────────────────────────────────────────────────────────────
def clear_database():
    with get_graph_driver().session() as session:
        session.run('MATCH (n) DETACH DELETE n')


async def add_episode_async(text, name, ref_time):
    kwargs = {}
    if tracer:
        kwargs['tracer'] = tracer
        kwargs['trace_span_prefix'] = 'graphiti.app'
    g = Graphiti(neo4j_uri, neo4j_user, neo4j_password, **kwargs)
    try:
        await g.add_episode(
            name=name,
            episode_body=text,
            source=EpisodeType.text,
            source_description='User input via UI',
            reference_time=ref_time,
        )
    finally:
        await g.close()


def get_all_graph_data(cache_key: int = 0) -> pd.DataFrame:
    rows = []
    with get_graph_driver().session() as session:
        # ── Entity edges (have fact, valid_at, invalid_at) ──
        result = session.run(
            """
            MATCH (a:Entity)-[r]->(b:Entity)
            WHERE r.fact IS NOT NULL
            RETURN
              a.name          AS source,
              type(r)         AS rel_type,
              r.name          AS rel_name,
              r.fact          AS fact,
              r.valid_at      AS valid_at,
              r.invalid_at    AS invalid_at,
              r.created_at    AS created_at,
              b.name          AS target
            """
        )
        for rec in result:
            rows.append(
                {
                    'Source': rec['source'],
                    'Relationship': rec['rel_name'] or rec['rel_type'],
                    'Target': rec['target'],
                    'Fact': rec['fact'],
                    'Valid At': str(rec['valid_at']) if rec['valid_at'] else None,
                    'Invalidated At': str(rec['invalid_at']) if rec['invalid_at'] else None,
                    'Created At': str(rec['created_at']) if rec['created_at'] else None,
                    '_active': rec['invalid_at'] is None,
                }
            )
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def get_episodic_nodes(cache_key: int = 0) -> pd.DataFrame:
    """Return Episodic nodes with their real schema fields."""
    rows = []
    with get_graph_driver().session() as session:
        result = session.run(
            """
            MATCH (e:Episodic)
            RETURN
              e.name                AS name,
              e.source              AS source_type,
              e.source_description  AS description,
              e.content             AS content,
              e.valid_at            AS reference_time,
              e.created_at          AS ingested_at
            ORDER BY e.valid_at DESC
            """
        )
        for rec in result:
            rows.append(
                {
                    'Episode Name': rec['name'],
                    'Source Type': rec['source_type'],
                    'Description': rec['description'],
                    'Reference Time': str(rec['reference_time']) if rec['reference_time'] else None,
                    'Ingested At': str(rec['ingested_at']) if rec['ingested_at'] else None,
                    'Content Preview': (rec['content'] or '')[:120]
                    + ('…' if len(rec['content'] or '') > 120 else ''),
                }
            )
    return pd.DataFrame(rows) if rows else pd.DataFrame()


def get_graph_stats(cache_key: int = 0) -> dict:
    with get_graph_driver().session() as session:
        return {
            'entities': session.run('MATCH (n:Entity)   RETURN count(n) AS c').single()['c'],
            'episodes': session.run('MATCH (n:Episodic)  RETURN count(n) AS c').single()['c'],
            'active': session.run(
                'MATCH (a:Entity)-[r]->(b:Entity) WHERE r.fact IS NOT NULL AND r.invalid_at IS NULL  RETURN count(r) AS c'
            ).single()['c'],
            'invalidated': session.run(
                'MATCH (a:Entity)-[r]->(b:Entity) WHERE r.fact IS NOT NULL AND r.invalid_at IS NOT NULL RETURN count(r) AS c'
            ).single()['c'],
        }


def get_entities(cache_key: int = 0) -> list[str]:
    with get_graph_driver().session() as session:
        result = session.run(
            'MATCH (n:Entity) WHERE n.name IS NOT NULL RETURN DISTINCT n.name AS name ORDER BY n.name'
        )
        return [r['name'] for r in result]


def get_entity_timeline(name: str, cache_key: int = 0) -> pd.DataFrame:
    rows = []
    with get_graph_driver().session() as session:
        result = session.run(
            """
            MATCH (a)-[r]->(b)
            WHERE (a.name = $name OR b.name = $name)
              AND type(r) <> 'HAS_EPISODE'
              AND type(r) <> 'NEXT_EPISODE'
              AND type(r) <> 'VALID_AT'
            RETURN
              a.name       AS source,
              r.name       AS rel,
              b.name       AS target,
              r.fact       AS fact,
              r.valid_at   AS valid_at,
              r.invalid_at AS invalid_at
            ORDER BY r.valid_at ASC
            """,
            name=name,
        )
        for rec in result:
            rows.append(
                {
                    'Source': rec['source'],
                    'Relation': rec['rel'],
                    'Target': rec['target'],
                    'Fact': rec['fact'],
                    'Valid At': str(rec['valid_at']) if rec['valid_at'] else '—',
                    'Invalidated At': str(rec['invalid_at']) if rec['invalid_at'] else None,
                    'Status': 'Invalidated' if rec['invalid_at'] else 'Active',
                }
            )
    return pd.DataFrame(rows) if rows else pd.DataFrame()


# ─── Langfuse metrics (uses SDK, NOT raw HTTP — avoids 429) ─────────────────
# IMPORTANT: this function has its OWN cache — NEVER call st.cache_data.clear()
# globally or this will be wiped and cause rate-limit problems.
@st.cache_data(ttl=300)  # 5-minute TTL; only clear via get_langfuse_metrics.clear()
def get_langfuse_metrics(limit: int = 20):
    pk = (os.environ.get('LANGFUSE_PUBLIC_KEY', '') or '').strip().strip('"')
    sk = (os.environ.get('LANGFUSE_SECRET_KEY', '') or '').strip().strip('"')
    host = (
        (
            os.environ.get('LANGFUSE_BASE_URL', 'https://cloud.langfuse.com')
            or 'https://cloud.langfuse.com'
        )
        .strip()
        .strip('"')
    )
    if not pk or not sk:
        return None, 'Langfuse keys not configured in .env'
    try:
        from langfuse import Langfuse

        lf = Langfuse(public_key=pk, secret_key=sk, host=host)
        resp = lf.api.trace.list(limit=limit)
        traces = resp.data or []
        total = resp.meta.total_items if hasattr(resp, 'meta') and resp.meta else len(traces)
        rows = []
        total_cost = 0.0
        for tr in traces:
            cost = float(tr.total_cost or 0)
            total_cost += cost
            lat = round(float(tr.latency or 0), 2) if tr.latency else None
            rows.append(
                {
                    'Trace Name': tr.name or '—',
                    'Timestamp': str(tr.timestamp)[:19] if tr.timestamp else '—',
                    'Latency (s)': lat,
                    'Cost ($)': round(cost, 6) if cost else None,
                }
            )
        return {
            'total_traces': total,
            'total_cost': round(total_cost, 6),
            'rows': rows,
            'host': host,
        }, None
    except Exception as ex:
        return None, str(ex)


def _clear_graph_cache():
    """Clear only graph-data caches — never touches the Langfuse cache."""
    # We use a session-state counter to bust cached functions that accept cache_key.
    st.session_state['_cache_key'] = st.session_state.get('_cache_key', 0) + 1


# ═══════════════════════════════════════════════════════════════════════════════
# SIDEBAR
# ═══════════════════════════════════════════════════════════════════════════════
with st.sidebar:
    st.markdown('## 🕸️ Graphiti')
    st.caption('Temporal Knowledge Graph')
    st.divider()

    # ── Live graph stats ──
    ck = st.session_state.get('_cache_key', 0)
    try:
        stats = get_graph_stats(cache_key=ck)
        c1, c2 = st.columns(2)
        c1.metric('Entities', stats['entities'])
        c2.metric('Episodes', stats['episodes'])
        c3, c4 = st.columns(2)
        c3.metric('Active', stats['active'])
        c4.metric('Invalidated', stats['invalidated'])
    except Exception:
        st.info('Graph is empty.')

    st.divider()

    with st.expander('⚠️ Database', expanded=False):
        st.warning('Permanently deletes everything.')
        if st.button('🗑️ Clear Database', type='primary', use_container_width=True):
            clear_database()
            _clear_graph_cache()
            st.success('Cleared!')
            st.rerun()


# ═══════════════════════════════════════════════════════════════════════════════
# HEADER
# ═══════════════════════════════════════════════════════════════════════════════
st.markdown('# 🕸️ Graphiti — Temporal Knowledge Graph')
st.caption(
    'Facts are stored with timestamps. When new information contradicts an existing fact, '
    'the old fact is **invalidated** (not deleted) — full history is preserved.'
)
st.divider()

# ═══════════════════════════════════════════════════════════════════════════════
# TABS
# ═══════════════════════════════════════════════════════════════════════════════
tab_ingest, tab_knowledge, tab_entity, tab_search, tab_tracing = st.tabs(
    [
        '➕ Ingest',
        '📊 Knowledge Graph',
        '🔍 Entity Timeline',
        '🔎 Search',
        '📈 Tracing',
    ]
)

# ───────────────────────────────────────────────────────────────────────────
# TAB 1 — INGEST
# ───────────────────────────────────────────────────────────────────────────
with tab_ingest:
    st.markdown('### Add a Knowledge Episode')

    st.markdown(
        """<div class="info-box">
        <b>💡 How temporal changes work</b><br>
        Each episode is timestamped with its <b>Reference Date</b> (when the event actually happened).<br>
        When a new episode contradicts an earlier fact, Graphiti sets <code>invalid_at</code> on the old
        edge automatically — keeping full history.<br><br>
        <b>Best practice:</b> add each update as a <i>separate</i> episode with the <i>correct reference date</i>.
        </div>""",
        unsafe_allow_html=True,
    )

    st.markdown('---')

    if 'episode_log' not in st.session_state:
        st.session_state['episode_log'] = []

    col_form, col_log = st.columns([3, 2], gap='large')

    with col_form:
        episode_name = st.text_input(
            'Episode Name',
            value='Status Update',
            help='A short label for this piece of information.',
        )

        st.markdown('**Reference Date** — *when did this event actually happen?*')
        rd1, rd2 = st.columns(2)
        with rd1:
            ref_date = st.date_input(
                'Date', value=datetime.now(timezone.utc).date(), label_visibility='collapsed'
            )
        with rd2:
            ref_time_val = st.time_input(
                'Time (UTC)', value=datetime.now(timezone.utc).time(), label_visibility='collapsed'
            )

        text_input = st.text_area(
            'Episode Text',
            height=200,
            placeholder='Describe a single event.\ne.g.  Mitra moved to Turin, Italy in September 2022.',
        )

        if st.button('🚀 Extract & Ingest', type='primary', disabled=not text_input.strip()):
            with st.spinner('Extracting entities and updating graph…'):
                dt = datetime.combine(ref_date, ref_time_val).replace(tzinfo=timezone.utc)
                asyncio.run(add_episode_async(text_input, episode_name, dt))
                st.session_state['episode_log'].append(
                    {
                        'name': episode_name,
                        'ref': dt.strftime('%Y-%m-%d'),
                        'preview': text_input[:90] + ('…' if len(text_input) > 90 else ''),
                        'at': datetime.now(timezone.utc).strftime('%H:%M:%S UTC'),
                    }
                )
            st.success('✅ Episode ingested!')
            _clear_graph_cache()

    with col_log:
        st.markdown('**📋 Session Log**')
        if not st.session_state['episode_log']:
            st.markdown(
                '<div class="warn-box">No episodes ingested yet.<br>'
                'Remember: add each update as a <b>separate episode</b> with the correct date.</div>',
                unsafe_allow_html=True,
            )
        else:
            for ep in reversed(st.session_state['episode_log']):
                st.info(f'**{ep["name"]}** · ref: {ep["ref"]} · {ep["at"]}\n\n{ep["preview"]}')


# ───────────────────────────────────────────────────────────────────────────
# TAB 2 — KNOWLEDGE GRAPH
# ───────────────────────────────────────────────────────────────────────────
with tab_knowledge:
    if st.button('🔄 Refresh', use_container_width=False):
        _clear_graph_cache()
        st.rerun()

    ck = st.session_state.get('_cache_key', 0)
    df = get_all_graph_data(cache_key=ck)
    edf = get_episodic_nodes(cache_key=ck)

    if df.empty and edf.empty:
        st.info('The graph is empty. Add some episodes in the Ingest tab.')
    else:
        active_df = df[df['_active']].drop(columns=['_active', 'Invalidated At'])
        hist_df = df[~df['_active']].drop(columns=['_active'])

        # ── Metric cards ──
        m1, m2, m3, m4 = st.columns(4)
        for col, val, label, cls in [
            (m1, len(active_df), 'Active Facts', 'val-green'),
            (m2, len(hist_df), 'Invalidated Facts', 'val-red'),
            (m3, len(edf), 'Episodes Ingested', 'val-blue'),
            (
                m4,
                len(df['Source'].dropna().unique()) if not df.empty else 0,
                'Unique Entities',
                'val-purple',
            ),
        ]:
            col.markdown(
                f'<div class="metric-card">'
                f'<div class="val {cls}">{val}</div>'
                f'<div class="lbl">{label}</div>'
                f'</div>',
                unsafe_allow_html=True,
            )

        st.markdown('---')

        # ── Active ──
        st.markdown('### ✅ Active Knowledge')
        st.caption('Facts with no `invalid_at` — the current world state.')
        if not active_df.empty:
            st.dataframe(active_df, use_container_width=True, hide_index=True)
        else:
            st.info('No active facts yet.')

        st.markdown('---')

        # ── Historical ──
        st.markdown('### 🗂️ Historical Knowledge *(Invalidated)*')
        st.caption(
            'Facts that were once true but superseded by newer information. '
            '`Invalidated At` shows when Graphiti detected the contradiction.'
        )
        if not hist_df.empty:
            st.dataframe(hist_df, use_container_width=True, hide_index=True)
        else:
            st.warning(
                'No invalidated facts yet. Make sure to add conflicting updates as **separate** '
                'episodes with the correct reference dates so Graphiti can detect contradictions.'
            )

        # ── Episodic provenance ──
        with st.expander('📌 Episode Sources & Timeline', expanded=False):
            st.caption(
                'Each row is a raw episode that was ingested. '
                'Reference Time is the date the event occurred; Ingested At is when it was added to the graph.'
            )
            if not edf.empty:
                st.dataframe(edf, use_container_width=True, hide_index=True)
            else:
                st.info('No episodes ingested yet.')


# ───────────────────────────────────────────────────────────────────────────
# TAB 3 — ENTITY TIMELINE
# ───────────────────────────────────────────────────────────────────────────
with tab_entity:
    st.markdown('### 🔍 Entity Timeline')
    st.caption(
        'Pick an entity to trace all its facts — active and historical — in chronological order.'
    )

    ck = st.session_state.get('_cache_key', 0)
    entities = get_entities(cache_key=ck)
    if not entities:
        st.info('No entities in the graph yet.')
    else:
        selected = st.selectbox('Entity', entities)
        tdf = get_entity_timeline(selected, cache_key=ck)

        if tdf.empty:
            st.info(f'No facts found for **{selected}**.')
        else:
            active_t = tdf[tdf['Status'] == 'Active']
            invalid_t = tdf[tdf['Status'] == 'Invalidated']
            c1, c2 = st.columns(2)
            c1.metric('Active Facts', len(active_t))
            c2.metric('Invalidated Facts', len(invalid_t))

            st.markdown('---')

            for _, row in tdf.iterrows():
                is_active = row['Status'] == 'Active'
                card_cls = 'fact-card active' if is_active else 'fact-card invalid'
                badge_cls = 'badge active' if is_active else 'badge invalid'
                badge_lbl = 'Active' if is_active else 'Invalidated'
                inv_line = (
                    ''
                    if is_active
                    else f'<div style="font-size:0.8rem;opacity:0.7;margin-top:4px;">❌ Invalidated: {row["Invalidated At"]}</div>'
                )
                st.markdown(
                    f"""<div class="tl-wrap"><div class="{card_cls}">
<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px">
  <span style="font-weight:600">{row['Source']} → {row['Target']}</span>
  <span class="{badge_cls}">{badge_lbl}</span>
</div>
<div style="margin-top:5px;opacity:0.85;font-size:0.9rem">{row['Fact'] or '—'}</div>
<div style="font-size:0.78rem;opacity:0.6;margin-top:4px">📅 Valid from: {row['Valid At']}{inv_line}</div>
</div></div>""",
                    unsafe_allow_html=True,
                )

            with st.expander('Raw data table'):
                st.dataframe(tdf, use_container_width=True, hide_index=True)


# ───────────────────────────────────────────────────────────────────────────
# TAB 4 — SEARCH
# ───────────────────────────────────────────────────────────────────────────
with tab_search:
    st.markdown('### 🔎 Semantic Search')
    st.caption('Hybrid vector + text search across all knowledge graph facts.')

    query = st.text_input(
        'Search query', placeholder='e.g.  Where does Mitra live?', label_visibility='collapsed'
    )
    n_results = st.slider('Max results', 3, 20, 10)

    if st.button('Search', type='primary', disabled=not query.strip()):
        with st.spinner('Searching…'):

            async def run_search(q, n):
                kwargs = {}
                if tracer:
                    kwargs['tracer'] = tracer
                g = Graphiti(neo4j_uri, neo4j_user, neo4j_password, **kwargs)
                try:
                    return await g.search(q, num_results=n)
                finally:
                    await g.close()

            results = asyncio.run(run_search(query, n_results))

        if not results:
            st.info('No results found.')
        else:
            st.markdown(f'**{len(results)} result(s)**')
            for i, edge in enumerate(results):
                is_active = edge.invalid_at is None
                card_cls = 'fact-card active' if is_active else 'fact-card invalid'
                badge_cls = 'badge active' if is_active else 'badge invalid'
                badge_lbl = 'Active' if is_active else 'Invalidated'
                valid_str = edge.valid_at.strftime('%Y-%m-%d') if edge.valid_at else '—'
                inv_str = edge.invalid_at.strftime('%Y-%m-%d') if edge.invalid_at else '—'
                st.markdown(
                    f"""<div class="{card_cls}">
<div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
  <span style="font-weight:600">#{i + 1} &nbsp;{edge.name or 'Fact'}</span>
  <span class="{badge_cls}">{badge_lbl}</span>
</div>
<div style="margin-top:6px;opacity:0.85">{edge.fact}</div>
<div style="font-size:0.78rem;opacity:0.6;margin-top:5px">
  📅 Valid: {valid_str} &nbsp;|&nbsp; Invalidated: {inv_str}
</div></div>""",
                    unsafe_allow_html=True,
                )


# ───────────────────────────────────────────────────────────────────────────
# TAB 5 — TRACING (Langfuse)
# ───────────────────────────────────────────────────────────────────────────
with tab_tracing:
    st.markdown('### 📈 Langfuse Tracing')

    lf_host = (
        (os.environ.get('LANGFUSE_BASE_URL', 'https://cloud.langfuse.com') or '').strip().strip('"')
    )
    lf_pk = (os.environ.get('LANGFUSE_PUBLIC_KEY', '') or '').strip().strip('"')

    if not lf_pk:
        st.warning(
            'Langfuse is not configured. Add `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, '
            'and `LANGFUSE_BASE_URL` to your `.env` file.'
        )
    else:
        st.caption(f'Project: **{lf_host}** · key: `{lf_pk[:12]}…`')

        n_traces = st.slider('Number of recent traces to load', 5, 100, 20)

        col_btn, _ = st.columns([1, 4])
        with col_btn:
            if st.button('🔄 Refresh', use_container_width=True):
                get_langfuse_metrics.clear()
                st.rerun()

        with st.spinner('Loading traces…'):
            metrics, err = get_langfuse_metrics(limit=n_traces)

        if err:
            st.error(f'**Langfuse error:** {err}')
        elif metrics:
            # ── Summary metrics ──
            m1, m2 = st.columns(2)
            m1.metric('Total Traces in Project', metrics['total_traces'])
            m2.metric('Cost for shown traces', f'${metrics["total_cost"]:.5f}')

            st.markdown('---')

            # ── Recent traces table ──
            st.markdown(f'**Last {n_traces} traces**')
            if metrics['rows']:
                df_traces = pd.DataFrame(metrics['rows'])
                st.dataframe(df_traces, use_container_width=True, hide_index=True)
            else:
                st.info('No traces recorded yet. Ingest an episode to start tracing.')

            st.markdown(
                f'[Open in Langfuse Dashboard ↗]({lf_host}/project)',
            )
        else:
            st.info('No trace data found.')
