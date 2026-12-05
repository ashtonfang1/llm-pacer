.PHONY: run test demo status env install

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
