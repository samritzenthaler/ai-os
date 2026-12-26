PYTHON ?= python3
IMAGE_ARGS ?= --model-id qwen2.5-3b-instruct-q4km

.PHONY: help test selfcheck benchmark plan image image-test

help:
	@echo "AI OS development targets"
	@echo "  make test       run the full unittest suite (no model download needed)"
	@echo "  make selfcheck  print environment readiness"
	@echo "  make benchmark  measure local inference (MODEL=..., defaults to auto)"
	@echo "  make plan       print an example plan without executing it"
	@echo "  make image      build the full installer ISO (needs root; see image/README.md)"
	@echo "  make image-test QEMU boot tests for a built ISO (ISO=...)"

test:
	$(PYTHON) -m unittest discover -s tests -v

selfcheck:
	$(PYTHON) -m aios selfcheck

benchmark:
	$(PYTHON) -m aios benchmark $(if $(MODEL),--model $(MODEL),) --runs 2

plan:
	$(PYTHON) -m aios plan "Build a lightweight Linux gaming system using i3, NVIDIA drivers, Steam, Proton, and minimal background services" --mode rootfs --target-root /mnt/aios-target

image:
	./image/build.sh $(IMAGE_ARGS)

image-test:
	@test -n "$(ISO)" || (echo "usage: make image-test ISO=image/out/aios-<version>-signed-amd64.iso" >&2; exit 2)
	./image/test-qemu.sh --iso "$(ISO)" --mode all
