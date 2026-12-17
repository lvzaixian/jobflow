.PHONY: resume test

resume:
	@PYTHONDONTWRITEBYTECODE=1 python3 scripts/run.py current --module .

test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
