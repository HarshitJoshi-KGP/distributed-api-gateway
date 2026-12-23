"""Rate limiter lab: try the gateway's five algorithms in the browser, with no Redis to install."""
import asyncio
import sys
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

from limiter_lab import ALGORITHMS, LUA_DIR, peak_in_any_window, race, replay  # noqa: E402

NAMES = {a: a.replace("_", " ").capitalize() for a in ALGORITHMS}
PATTERNS = {
    "Burst across a window edge": "Half the requests just before a window ends, half just after.",
    "Steady stream": "Evenly spaced requests.",
    "One spike": "Everything at the same moment.",
}

st.set_page_config(page_title="Rate limiter lab", page_icon="🚦", layout="wide")
st.title("Rate limiter lab")
st.caption("The Lua scripts and limiter class from the Distributed API Gateway, running on an in-memory Redis. "
           "Decisions are real. Speeds are not comparable to the benchmarks, which use a real Redis.")
compare, concurrency, code = st.tabs(["Compare algorithms", "Two gateways at once", "The Lua scripts"])

with compare:
    c1, c2, c3, c4 = st.columns(4)
    pattern = c1.selectbox("Traffic", list(PATTERNS))
    limit = c2.slider("Limit per window", 5, 50, 20)
    window = c3.slider("Window (seconds)", 1, 4, 2)
    total = c4.slider("Requests to send", 10, 150, 2 * limit)
    st.caption(PATTERNS[pattern])
    if pattern == "Steady stream":
        offsets = [2 * window * i / total for i in range(total)]
    elif pattern == "One spike":
        offsets = [0.1] * total
    else:
        offsets = [window - 0.15] * (total // 2) + [window + 0.05] * (total - total // 2)

    if st.button("Send the requests", type="primary"):
        with st.spinner("Sending in real time..."):
            st.session_state["replay"] = (asyncio.run(replay(offsets, limit, window)), limit, window, total)
    if "replay" in st.session_state:
        rows, used_limit, used_window, used_total = st.session_state["replay"]
        df = pd.DataFrame(rows)
        table = pd.DataFrame([{
            "Algorithm": NAMES[a],
            "Admitted": int(g["allowed"].sum()),
            "Rejected": int((~g["allowed"]).sum()),
            "Most in any window": peak_in_any_window(g.loc[g["allowed"], "second"].tolist(), used_window),
        } for a, g in df.groupby("algorithm", sort=False)])
        st.subheader(f"{used_total} requests, limit {used_limit} per {used_window} s")
        bars = alt.Chart(table).mark_bar(color="#257de0", cornerRadiusEnd=4, height=20).encode(
            x=alt.X("Most in any window:Q", title=f"Most requests admitted in any {used_window} s", axis=alt.Axis(tickMinStep=1)),
            y=alt.Y("Algorithm:N", sort=None, title=None, axis=alt.Axis(labelLimit=220)),
            tooltip=list(table.columns),
        )
        rule = alt.Chart(pd.DataFrame({"x": [used_limit]})).mark_rule(strokeDash=[4, 4], color="#ec4647", strokeWidth=2).encode(x="x:Q")
        st.altair_chart((bars + rule).properties(height=alt.Step(36)), width="stretch")
        st.dataframe(table, hide_index=True)
        st.caption("Dashed line: the limit. A fixed window forgets everything at the edge, so a burst across it can let "
                   "through twice the limit. Buckets go slightly over because they refill during the burst.")

with concurrency:
    st.write("All requests arrive at once, spread over several gateway instances that share one Redis.")
    c1, c2, c3 = st.columns(3)
    parallel = c1.slider("Requests at once", 10, 200, 50)
    cap = c2.slider("Limit", 1, 50, 10)
    instances = c3.slider("Gateway instances", 1, 5, 2)
    result = asyncio.run(race(parallel, cap, instances))
    a, b, c = st.columns(3)
    a.metric("Allowed by the limit", min(cap, parallel))
    b.metric("Admitted by the Lua script", result["lua"])
    c.metric("Admitted by read-then-write", result["naive"])
    st.caption("Read-then-write lets several requests see the same old count, so too many get through. "
               "The Lua script reads, decides and writes as one step inside Redis.")

with code:
    choice = st.selectbox("Algorithm", ALGORITHMS, format_func=NAMES.get)
    st.code((LUA_DIR / f"{choice}.lua").read_text(), language="lua")
