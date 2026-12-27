.PHONY: build-probes build-capture install install-wireshark-profile test test-capture smoke-capture status clean

REPO_DIR := $(CURDIR)
LOCAL_BIN := $(HOME)/.local/bin
WIRESHARK_PROFILE_DIR := $(HOME)/.config/wireshark/profiles/Skydive

build-probes:
	swiftc -O skydive-trace/probe/sdprobe.swift -o skydive-trace/probe/sdprobe
	swiftc -O skydive-trace/probe/sdoverlay.swift -o skydive-trace/probe/sdoverlay

CAPTURE := macos/skydive-capture
CAPTURE_APP := .build/SkydiveCapture.app
CAPTURE_LINK := .build/skydive-capture
INSTALL_APP := $(HOME)/Applications/SkydiveCapture.app
CAPTURE_FLAGS := -target $(shell uname -m)-apple-macosx15.0 -parse-as-library -warnings-as-errors
ifeq ($(shell uname -s),Darwin)
NATIVE_CAPTURE := $(shell test "$$(sw_vers -productVersion | cut -d. -f1)" -ge 15 && echo yes)
endif

build-capture: $(CAPTURE_LINK)

$(CAPTURE_LINK): $(wildcard $(CAPTURE)/*.swift) $(CAPTURE)/Info.plist Makefile
	python3 bin/skydive-auto-record build-capture --force --app-path "$(CAPTURE_APP)" --compat-link "$(CAPTURE_LINK)"

test-capture: build-capture
	swiftc $(CAPTURE_FLAGS) $(CAPTURE)/AudioTimeline.swift tests/AudioTimelineTests.swift -o .build/audio-tests
	.build/audio-tests
	swiftc $(CAPTURE_FLAGS) $(CAPTURE)/AudioTimeline.swift $(CAPTURE)/ReplayRing.swift tests/ReplayRingTests.swift -o .build/replay-ring-tests
	.build/replay-ring-tests

smoke-capture: build-capture
	python3 -B tests/smoke_capture.py

install: build-probes $(if $(NATIVE_CAPTURE),build-capture)
	mkdir -p "$(LOCAL_BIN)"
	ln -sf "$(REPO_DIR)/bin/skydive-auto-record" "$(LOCAL_BIN)/skydive-auto-record"
	ln -sf "$(REPO_DIR)/bin/skydive-replay" "$(LOCAL_BIN)/skydive-replay"
	$(if $(NATIVE_CAPTURE),python3 bin/skydive-auto-record build-capture --app-path "$(CAPTURE_APP)" --compat-link "$(CAPTURE_LINK)" --install-app "$(INSTALL_APP)")
	@echo "Installed symlink: $(LOCAL_BIN)/skydive-replay -> $(REPO_DIR)/bin/skydive-replay"
	@echo "Installed symlink: $(LOCAL_BIN)/skydive-auto-record -> $(REPO_DIR)/bin/skydive-auto-record"

install-wireshark-profile:
	mkdir -p "$(WIRESHARK_PROFILE_DIR)"
	cp wireshark-profile/dfilter_buttons wireshark-profile/heuristic_protos "$(WIRESHARK_PROFILE_DIR)/"
	@echo "Installed Wireshark profile -> $(WIRESHARK_PROFILE_DIR)"

test: $(if $(NATIVE_CAPTURE),test-capture)
	python3 -m py_compile bin/skydive-replay skydive-replay/*.py
	python3 -m py_compile bin/skydive-auto-record skydive-observe/*.py skydive-trace/skydive_trace.py tests/make_synthetic_pcap.py tests/test_auto_record.py
	python3 -m unittest discover -s tests -p 'test_*.py'
	bash -n skydive-observe/sd.sh
	mkdir -p .build
	python3 tests/make_synthetic_pcap.py .build/skydive-observe-helper-test.pcap
	python3 skydive-observe/pcap_explain.py .build/skydive-observe-helper-test.pcap --local 10.18.200.22 >/dev/null
	rm -f .build/skydive-observe-helper-test.pcap
	./skydive-observe/sd.sh help >/dev/null
	@echo "All syntax & synthetic pcap tests passed."

status:
	./bin/skydive-auto-record status

clean:
	rm -rf .build/SkydiveCapture.app .build/skydive-capture .build/audio-tests .build/replay-ring-tests
	rm -f skydive-trace/probe/sdprobe skydive-trace/probe/sdoverlay
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
