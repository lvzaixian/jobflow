.PHONY: resume test

resume:
	@set -eu; \
	mkdir -p .build; \
	test -f content.tex || cp example.tex content.tex; \
	latexmk -quiet -xelatex -interaction=nonstopmode -halt-on-error -file-line-error -no-shell-escape -outdir=.build -jobname=resume template.tex; \
	test -s .build/resume.pdf; \
	cp .build/resume.pdf resume.pdf.tmp; \
	mv -f resume.pdf.tmp resume.pdf; \
	printf 'PDF: resume/resume.pdf\n'

test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
