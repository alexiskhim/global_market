"""Streamlit entrypoint that runs the existing Global Market Radar and adds the stock scanner.

Keep the original app.py unchanged. In Streamlit Community Cloud, change the
Main file path from app.py to app_scanner.py after uploading this file.
"""
import runpy

# Run the existing dashboard exactly as before.
runpy.run_path("app.py", run_name="__main__")

# Then append the KOSPI/KOSDAQ scanner to the same Streamlit page.
from stock_scanner import render_stock_scanner

render_stock_scanner()
