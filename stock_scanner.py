from __future__ import annotations
from datetime import date, timedelta
import os
import time
import pandas as pd
import streamlit as st
import yfinance as yf

MIN_MARKET_CAP_KRW = 100_000_000_000
BATCH_SIZE = 80

def _set_krx_credentials() -> None:
    try:
        krx_id, krx_pw = st.secrets["KRX_ID"], st.secrets["KRX_PW"]
    except Exception as exc:
        raise RuntimeError("Streamlit Secrets에 KRX_ID와 KRX_PW가 모두 등록되어 있는지 확인해 주세요.") from exc
    if not str(krx_id).strip() or not str(krx_pw).strip():
        raise RuntimeError("KRX_ID 또는 KRX_PW가 비어 있습니다. Streamlit Secrets를 확인해 주세요.")
    os.environ["KRX_ID"] = str(krx_id).strip()
    os.environ["KRX_PW"] = str(krx_pw).strip()

def _build_universe(as_of: date) -> tuple[pd.DataFrame, str]:
    _set_krx_credentials()
    try:
        from pykrx import stock
    except ImportError as exc:
        raise RuntimeError("pykrx가 설치되지 않았습니다. requirements.txt를 확인해 주세요.") from exc
    last_error = None
    for offset in range(11):
        day = (as_of - timedelta(days=offset)).strftime("%Y%m%d")
        parts = []
        try:
            for market in ("KOSPI", "KOSDAQ"):
                cap = stock.get_market_cap_by_ticker(day, market=market)
                if cap is None or cap.empty:
                    continue
                cap = cap.reset_index().rename(columns={cap.reset_index().columns[0]: "ticker"})
                if "시가총액" not in cap.columns:
                    raise RuntimeError(f"{market} 응답에 시가총액 열이 없습니다. 수신 열: {list(cap.columns)}")
                cap["market"] = market
                parts.append(cap[["ticker", "시가총액", "market"]])
            if not parts:
                last_error = RuntimeError(f"{day} 기준 시가총액 자료가 비어 있습니다.")
                continue
            universe = pd.concat(parts, ignore_index=True)
            universe["ticker"] = universe["ticker"].astype(str).str.zfill(6)
            universe["시가총액"] = pd.to_numeric(universe["시가총액"], errors="coerce")
            universe = universe.dropna(subset=["시가총액"])
            universe = universe[universe["시가총액"] >= MIN_MARKET_CAP_KRW].copy()
            universe["symbol"] = universe.apply(lambda r: f"{r['ticker']}.KS" if r["market"] == "KOSPI" else f"{r['ticker']}.KQ", axis=1)
            name_map = {}
            for market in ("KOSPI", "KOSDAQ"):
                try:
                    for ticker in stock.get_market_ticker_list(day, market=market):
                        name_map[ticker] = stock.get_market_ticker_name(ticker)
                except Exception:
                    pass
            universe["종목명"] = universe["ticker"].map(name_map).fillna(universe["ticker"])
            return universe.sort_values("시가총액", ascending=False).reset_index(drop=True), day
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"KRX 종목·시가총액 자료 조회 실패 (최근 11일): {last_error or '자료 없음'}")

@st.cache_data(ttl=3600, show_spinner=False)
def load_universe(as_of_iso: str):
    return _build_universe(date.fromisoformat(as_of_iso))

@st.cache_data(ttl=1800, show_spinner=False)
def download_daily_prices(symbols: tuple[str, ...], period: str = "9mo"):
    result = {}
    for start in range(0, len(symbols), BATCH_SIZE):
        batch = list(symbols[start:start + BATCH_SIZE])
        raw = yf.download(tickers=batch, period=period, interval="1d", auto_adjust=False, group_by="ticker", threads=True, progress=False)
        if raw is None or raw.empty:
            continue
        if isinstance(raw.columns, pd.MultiIndex):
            level0, level1 = set(raw.columns.get_level_values(0)), set(raw.columns.get_level_values(1))
            for symbol in batch:
                if symbol in level0:
                    frame = raw[symbol].copy()
                elif symbol in level1:
                    frame = raw.xs(symbol, axis=1, level=1).copy()
                else:
                    continue
                if {"Open", "High", "Low", "Close", "Volume"}.issubset(frame.columns):
                    result[symbol] = frame.dropna(subset=["Close"])
        elif len(batch) == 1 and {"Open", "High", "Low", "Close", "Volume"}.issubset(raw.columns):
            result[batch[0]] = raw.dropna(subset=["Close"])
        time.sleep(0.15)
    return result

def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    return 100 - (100 / (1 + rs))

def _cmf(frame: pd.DataFrame, period: int = 20) -> float | None:
    spread = (frame["High"] - frame["Low"]).replace(0, float("nan"))
    multiplier = ((frame["Close"] - frame["Low"] - (frame["High"] - frame["Close"])) / spread).fillna(0)
    volume = frame["Volume"].tail(period)
    denom = volume.sum()
    if pd.isna(denom) or denom <= 0:
        return None
    return float((multiplier.tail(period) * volume).sum() / denom)

def score_stock(frame: pd.DataFrame) -> dict | None:
    required = {"Open", "High", "Low", "Close", "Volume"}
    if frame is None or frame.empty or not required.issubset(frame.columns):
        return None
    df = frame.copy()
    for col in required:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=["Close", "Volume"])
    if len(df) < 125:
        return None
    close, volume = df["Close"], df["Volume"]
    ma5, ma20, ma60 = close.rolling(5).mean(), close.rolling(20).mean(), close.rolling(60).mean()
    latest = float(close.iloc[-1])
    change_pct = float((close.iloc[-1] / close.iloc[-2] - 1) * 100)
    drawdown20 = (latest / float(close.tail(20).max()) - 1) * 100
    trend = (8 if latest > ma60.iloc[-1] else 0) + (7 if ma20.iloc[-1] > ma60.iloc[-1] else 0) + (5 if ma60.iloc[-1] > ma60.iloc[-6] else 0)
    d20, d60 = abs(latest / float(ma20.iloc[-1]) - 1) * 100, abs(latest / float(ma60.iloc[-1]) - 1) * 100
    pullback = 10 if d20 <= 3 or d60 <= 3 else 0
    if -12 <= drawdown20 <= -2:
        pullback += 10
    elif -16 <= drawdown20 < -12:
        pullback += 5
    flow, cmf20 = 0, _cmf(df)
    if cmf20 is not None and cmf20 > 0:
        flow += 10
    obv = volume.where(close.diff() > 0, -volume.where(close.diff() < 0, 0)).fillna(0).cumsum()
    if len(obv) >= 25 and obv.tail(5).mean() > obv.iloc[-25:-5].mean():
        flow += 8
    recent, delta = df.tail(10), df.tail(10)["Close"].diff()
    upv, downv = recent.loc[delta > 0, "Volume"].mean(), recent.loc[delta < 0, "Volume"].mean()
    if pd.notna(upv) and pd.notna(downv) and upv > downv:
        flow += 7
    rsi = _rsi(close).iloc[-1]
    rebound = 8 if latest > ma5.iloc[-1] and ma5.iloc[-1] > ma5.iloc[-3] else 0
    if pd.notna(rsi) and 40 <= rsi <= 65:
        rebound += 4
    if change_pct > 0:
        rebound += 3
    return {
        "점수": trend + pullback + flow + rebound, "추세": trend, "조정": pullback,
        "거래량·흐름": flow, "반등": rebound, "종가": latest, "등락률(%)": change_pct,
        "MA20 대비(%)": (latest / float(ma20.iloc[-1]) - 1) * 100,
        "MA60 대비(%)": (latest / float(ma60.iloc[-1]) - 1) * 100,
        "20일 고점 대비(%)": drawdown20, "RSI(14)": float(rsi) if pd.notna(rsi) else None,
        "CMF(20)": cmf20, "거래량(주)": int(volume.iloc[-1])
    }

def render_stock_scanner() -> None:
    st.header("8. 코스피·코스닥 종목 신호 스캐너")
    st.write("시가총액 1,000억 원 이상 종목 중 상승 추세 속 조정과 반등 초기 신호를 일봉 기준으로 탐색합니다.")
    as_of = st.date_input("스캐너 기준 날짜", value=date.today(), max_value=date.today(), key="scanner_date")
    min_score = st.slider("최소 신호 점수", 30, 80, 50, 5, key="scanner_min_score")
    st.caption("무료 공개 데이터는 지연·누락될 수 있습니다. 거래량 지표는 기관·외국인의 매집을 증명하지 않습니다.")
    if not st.button("전체 종목 스캔 시작", type="primary", key="run_stock_scanner"):
        st.info("기준 날짜와 최소 점수를 선택한 뒤 스캔을 시작해 주세요.")
        return
    try:
        with st.spinner("KRX 종목 목록과 시가총액 조회 중..."):
            universe, actual_day = load_universe(as_of.isoformat())
        if universe.empty:
            st.warning("시가총액 1,000억 원 이상 대상 종목이 없습니다.")
            return
        st.info(f"종목 기준일: {actual_day} · 대상 종목: {len(universe):,}개")
        with st.spinner("일봉 데이터 조회 및 분석 중..."):
            prices = download_daily_prices(tuple(universe["symbol"].tolist()))
        records = []
        for row in universe.itertuples(index=False):
            metrics = score_stock(prices.get(row.symbol))
            if metrics is not None:
                records.append({"종목명": row.종목명, "종목코드": row.ticker, "시장": row.market,
                                "시가총액(억원)": round(row.시가총액 / 100_000_000), **metrics})
        if not records:
            st.error("분석 가능한 가격 데이터가 없습니다. Yahoo Finance 데이터 상태를 확인해 주세요.")
            return
        result = pd.DataFrame(records).sort_values(["점수", "시가총액(억원)"], ascending=[False, False])
        candidates = result[result["점수"] >= min_score]
        c1, c2 = st.columns(2)
        c1.metric("분석 완료 종목", f"{len(result):,}개")
        c2.metric("기준 점수 이상 후보", f"{len(candidates):,}개")
        st.subheader("신호 후보")
        st.dataframe(candidates, use_container_width=True, hide_index=True)
        with st.expander("전체 분석 결과"):
            st.dataframe(result, use_container_width=True, hide_index=True)
        st.download_button("후보 종목 CSV 다운로드", candidates.to_csv(index=False).encode("utf-8-sig"),
                           file_name=f"stock_signals_{as_of:%Y%m%d}.csv", mime="text/csv")
        st.warning("외국인·기관 순매수 데이터는 아직 연결되지 않았습니다. OBV·CMF는 수급 대리 지표이지 매집 판정이나 매수 추천이 아닙니다.")
    except Exception as exc:
        st.error(f"스캔 실패: {exc}")
