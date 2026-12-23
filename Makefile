.PHONY: build-probes install install-wireshark-profile test status clean

REPO_DIR := $(CURDIR)
LOCAL_BIN := $(HOME)/.local/bin
WIRESHARK_PROFILE_DIR := $(HOME)/.config/wireshark/profiles/Skydive

build-probes:
	swiftc -O skydive-trace/probe/sdprobe.swift -o skydive-trace/probe/sdprobe
	swiftc -O skydive-trace/probe/sdoverlay.swift -o skydive-trace/probe/sdoverlay

install: build-probes
	mkdir -p "$(LOCAL_BIN)"
	ln -sf "$(REPO_DIR)/bin/skydive-auto-record" "$(LOCAL_BIN)/skydive-auto-record"
	@echo "Installed symlink: $(LOCAL_BIN)/skydive-auto-record -> $(REPO_DIR)/bin/skydive-auto-record"

install-wireshark-profile:
	mkdir -p "$(WIRESHARK_PROFILE_DIR)"
	cp wireshark-profile/dfilter_buttons wireshark-profile/heuristic_protos "$(WIRESHARK_PROFILE_DIR)/"
	@echo "Installed Wireshark profile -> $(WIRESHARK_PROFILE_DIR)"

test:
	python3 -m py_compile bin/skydive-auto-record skydive-observe/*.py skydive-trace/skydive_trace.py tests/make_synthetic_pcap.py tests/test_auto_record.py
	python3 -m unittest tests/test_auto_record.py
	bash -n skydive-observe/sd.sh
	python3 tests/make_synthetic_pcap.py /tmp/skydive-observe-helper-test.pcap
	python3 skydive-observe/pcap_explain.py /tmp/skydive-observe-helper-test.pcap --local 10.18.200.22 >/dev/null
	rm -f /tmp/skydive-observe-helper-test.pcap
	./skydive-observe/sd.sh help >/dev/null
	@echo "All syntax & synthetic pcap tests passed."

status:
	./bin/skydive-auto-record status

clean:
	rm -f skydive-trace/probe/sdprobe skydive-trace/probe/sdoverlay
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
