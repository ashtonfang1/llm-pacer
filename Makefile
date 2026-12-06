.PHONY: run test demo status env install check-site indexnow

install:
	pip install -e .

run:
	python3 -m llm_pacer serve --config examples/pacer.config.json

demo:
	python3 -m llm_pacer demo

test:
	python3 -m unittest discover -s tests -v

status:
	python3 -m llm_pacer status

env:
	python3 -m llm_pacer env

# Validate the assembled Pages site exactly as CI does.
check-site:
	rm -rf _site && mkdir -p _site && cp -r site/. _site/ && \
	mkdir -p _site/assets && cp assets/demo.gif assets/social-preview.png _site/assets/ && \
	python3 scripts/validate_site.py _site

# Ask Bing, Yandex and the other IndexNow partners to recrawl the sitemap.
indexnow:
	python3 scripts/indexnow.py
