@echo off
if not exist config.toml copy config.example.toml config.toml
set "PYTHONPATH=%CD%\src"
python -m arbitrage_scanner run --config config.toml
