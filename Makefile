PYTHON ?= python3
OUT ?= out
IMAGES := $(shell $(PYTHON) scripts/images.py list)

# Only the fixed targets are .PHONY: make never applies pattern rules
# (build/%, check/%, ...) to .PHONY targets, so listing those here would turn
# them into silent no-ops. No files are named build/IMAGE etc., so the pattern
# targets always run anyway.
.PHONY: help list clean

help:
	@echo "Images: $(IMAGES)"
	@echo
	@echo "  make build/IMAGE      build IMAGE into $(OUT)/"
	@echo "  make check/IMAGE      static checks; writes $(OUT)/IMAGE.manifest.json"
	@echo "  make boot-test/IMAGE  QEMU boot test (IMAGEs with boot_test set)"
	@echo "  make test/IMAGE       check + boot-test"
	@echo "  make clean            remove $(OUT)/"

list:
	@$(PYTHON) scripts/images.py list

build/%:
	scripts/build.sh $* $(OUT)

check/%:
	$(PYTHON) tests/check.py $* --dir $(OUT)

boot-test/%:
	@$(PYTHON) scripts/images.py get $* kind > /dev/null  # fail on unknown images
	@case "$$($(PYTHON) scripts/images.py get $* boot_test 2>/dev/null)" in \
	  ipa) $(PYTHON) tests/boot_ipa.py $* --dir $(OUT) ;; \
	  esp) $(PYTHON) tests/boot_esp.py $* --dir $(OUT) ;; \
	  *) echo "$* has no boot test" ;; \
	esac

test/%: check/% boot-test/%
	@true

clean:
	rm -rf $(OUT)
