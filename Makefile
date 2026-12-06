# Without Docker (needs Python 3.12 and `tesseract` on PATH)
setup:
	python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
run:
	.venv/bin/uvicorn app.main:app --port 8000
outputs:
	.venv/bin/python -m eval.run_packs
eval:
	.venv/bin/python -m eval.score
.PHONY: setup run outputs eval
