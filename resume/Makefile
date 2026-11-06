.PHONY: resume test

resume:
	@set -eu; \
	mkdir -p .build; \
	test -f content.tex || cp example.tex content.tex; \
	latexmk -quiet -xelatex -interaction=nonstopmode -halt-on-error -file-line-error -no-shell-escape -outdir=.build -jobname=resume template.tex; \
	test -s .build/resume.pdf; \
	test "$$(LC_ALL=C pdfinfo .build/resume.pdf | awk '/^Pages:/ {print $$2}')" = 1 || { printf '简历超过一页，请调整内容后再导出图片。\n' >&2; exit 1; }; \
	pdftoppm -q -singlefile -r 300 -png .build/resume.pdf .build/resume; \
	test -s .build/resume.png; \
	cp .build/resume.pdf resume.pdf.tmp; \
	cp .build/resume.png resume.png.tmp; \
	mv -f resume.pdf.tmp resume.pdf; \
	mv -f resume.png.tmp resume.png; \
	printf '图片: resume/resume.png\nPDF: resume/resume.pdf\n'

test:
	@PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
