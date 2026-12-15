"""render_config.py: the SDR settings from the environment, the rules for USB and SDRplay devices, and the
rendered config.json, talkgroups.csv and coverage line (with the repo's trunk-recorder.json template)."""
import csv
import json
import os
import shutil

import pytest
from conftest import ROOT

from tacn_scanner.recorder import render_config as rc


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Clears the SDR settings, and points the config and run directories at tmp_path."""
    for k in list(os.environ):
        if k.startswith(("SDR_", "SDR2_")):
            monkeypatch.delenv(k)
    config, run = tmp_path / "config", tmp_path / "run"
    config.mkdir()
    shutil.copy(os.path.join(ROOT, "config", "trunk-recorder.json"), config)
    (config / "talkgroups.tsv").write_text("# tgid\tname\n1027\tCPD A\tChattanooga PD\tlaw\n1061\n")
    (config / "whitelist.tsv").write_text("# record these\n1027\n1061  # fire\n\n2000\t# no name\nabc\n")
    monkeypatch.setattr(rc, "CONFIG_DIR", str(config))
    monkeypatch.setattr(rc, "RUN_DIR", str(run))

    def set_env(**kw):
        for k, v in kw.items():
            monkeypatch.setenv(k, v)
    set_env.config, set_env.run = config, run
    return set_env


def rendered(env):
    with open(env.run / "config.json") as f:
        cfg = json.load(f)
    with open(env.run / "talkgroups.csv") as f:
        rows = list(csv.reader(f))
    return cfg, rows


def exits(match):
    return pytest.raises(SystemExit, match=match)


# ---------------------------------------------------------------- devices()

def test_one_rtl_tcp_dongle(env):
    env(SDR_HOST="10.0.0.5")
    assert rc.devices() == [("rtl_tcp=10.0.0.5:1234", "LNA:40", 0.0)]


def test_two_rtl_tcp_dongles_share_the_host_gain_and_ppm(env):
    env(SDR_HOST="10.0.0.5", SDR_GAINS="LNA:30", SDR_PPM="-4", SDR2_PORT="1235")
    assert rc.devices() == [("rtl_tcp=10.0.0.5:1234", "LNA:30", -4.0), ("rtl_tcp=10.0.0.5:1235", "LNA:30", -4.0)]
    env(SDR2_HOST="10.0.0.6", SDR2_GAINS="LNA:20", SDR2_PPM="1.5")
    assert rc.devices()[1] == ("rtl_tcp=10.0.0.6:1235", "LNA:20", 1.5)


def test_nothing_configured(env):
    with exits("SDR_HOST or SDR_ARGS must be set"):
        rc.devices()
    env(SDR_HOST=" ", SDR_ARGS="")
    with exits("SDR_HOST or SDR_ARGS"):
        rc.devices()


@pytest.mark.parametrize(("name", "value"), [("SDR_PPM", "abc"), ("SDR_PPM", "nan"), ("SDR_PPM", "inf"),
                                             ("SDR2_PPM", "-4ppm")])
def test_bad_ppm_names_the_setting(env, name, value):
    env(SDR_HOST="h", SDR2_PORT="1235", **{name: value})
    with exits(f"{name}={value}: must be a number"):
        rc.devices()


def test_usb_dongles_need_the_usb_override(env):
    env(SDR_ARGS="rtl=0", SDR2_ARGS="rtl=1")
    with exits("rtl=0, rtl=1: a USB SDR needs compose.usb.yaml"):
        rc.devices()
    env(SDR_USB="1")
    assert [d[0] for d in rc.devices()] == ["rtl=0", "rtl=1"]


def test_one_usb_and_one_remote(env):
    env(SDR_ARGS="rtl=00000101", SDR_HOST="h", SDR2_PORT="1235", SDR_USB="1")
    assert [d[0] for d in rc.devices()] == ["rtl=00000101", "rtl_tcp=h:1235"]


def test_both_sdrs_on_one_dongle_is_refused(env):
    env(SDR_ARGS="rtl=0", SDR2_ARGS="rtl=0", SDR_USB="1")
    with exits("Both SDRs are set to rtl=0"):
        rc.devices()


def test_sdrplay_rules(env):
    env(SDR_ARGS="soapy=0,driver=sdrplay", SDR_GAINS="RFGR:3,IFGR:40")
    with exits("needs compose.usb.yaml and compose.sdrplay.yaml"):
        rc.devices()
    env(SDR_SDRPLAY="1")
    with exits("a USB SDR needs compose.usb.yaml"):
        rc.devices()
    env(SDR_USB="1")
    assert rc.devices() == [("soapy=0,driver=sdrplay", "RFGR:3,IFGR:40", 0.0)]
    env(SDR2_PORT="1235", SDR_HOST="h")
    with exits("Leave SDR2_PORT and SDR2_ARGS empty"):
        rc.devices()


def test_sdrplay_must_be_the_first_sdr(env):
    env(SDR_HOST="h", SDR2_ARGS="soapy=0,driver=sdrplay", SDR_USB="1", SDR_SDRPLAY="1")
    with exits("must be the first SDR"):
        rc.devices()


# ---------------------------------------------------------------- main()

def test_main_two_rtl_tcp_dongles(env, capsys):
    env(SDR_HOST="10.0.0.5", SDR_GAINS="LNA:41", SDR_PPM="-4", SDR2_PORT="1235", SDR2_GAINS="LNA:45", SDR2_PPM="-3.5")
    rc.main()
    cfg, rows = rendered(env)
    s1, s2 = cfg["sources"]
    assert (s1["device"], s1["gain"], s1["ppm"]) == ("rtl_tcp=10.0.0.5:1234", 40.2, -4.0)   # snapped to R820T steps
    assert (s2["device"], s2["gain"], s2["ppm"]) == ("rtl_tcp=10.0.0.5:1235", 44.5, -3.5)
    assert rows[0] == ["Decimal", "Mode", "Alpha Tag", "Description", "Tag", "Category"]
    assert rows[1:] == [["1027", "D", "CPD A", "CPD A", "Public Safety", "Chattanooga"],
                        ["1061", "D", "1061", "1061", "Public Safety", "Chattanooga"],    # no name: the tgid
                        ["2000", "D", "2000", "2000", "Public Safety", "Chattanooga"]]
    out = capsys.readouterr().out
    assert "-> 7 site channels" in out and "-> 9 site channels" in out
    assert "Coverage: 16/16 site channels  talkgroups=3" in out
    assert not os.path.exists(env.run / "config.json.tmp")
    assert (env.run / "media").is_dir()


def test_main_one_dongle_covers_part_of_the_site(env, capsys):
    env(SDR_HOST="h", SDR_GAINS="no number")
    rc.main()
    cfg, _ = rendered(env)
    assert len(cfg["sources"]) == 1 and cfg["sources"][0]["gain"] == 40.2   # default 40, snapped
    assert "Coverage: 7/16 site channels; not covered: 856.7625, 856.9625" in capsys.readouterr().out


def test_main_sdrplay(env, capsys):
    env(SDR_ARGS="soapy=0,driver=sdrplay", SDR_GAINS="rfgr:3, IFGR:40", SDR_PPM="0.25", SDR_USB="1", SDR_SDRPLAY="1")
    rc.main()
    cfg, _ = rendered(env)
    [s] = cfg["sources"]
    assert "gain" not in s
    assert s["gainSettings"] == {"RFGR": 3, "IFGR": 40}
    assert (s["center"], s["rate"], s["digitalRecorders"], s["ppm"]) == (856412500, 6000000, 10, 0.25)
    assert "Coverage: 16/16 site channels" in capsys.readouterr().out


@pytest.mark.parametrize(("gains", "message"), [
    ("LNA:40", "takes IFGR and RFGR"), ("RFGR:10", "RFGR must be 0-9"), ("IFGR:19", "IFGR must be 20-59"),
    ("RFGR:-1", "takes IFGR and RFGR"), (",", "SDR_GAINS must be set"),
])
def test_main_sdrplay_bad_gains(env, gains, message):
    env(SDR_ARGS="soapy=0,driver=sdrplay", SDR_GAINS=gains, SDR_USB="1", SDR_SDRPLAY="1")
    with exits(message):
        rc.main()


def test_main_empty_whitelist(env):
    env(SDR_HOST="h")
    (env.config / "whitelist.tsv").write_text("# 1027\n\n  # nothing\n")
    with exits("lists no talkgroups"):
        rc.main()


def test_main_more_sdrs_than_template_sources(env):
    env(SDR_HOST="h", SDR2_PORT="1235")
    cfg = json.loads((env.config / "trunk-recorder.json").read_text())
    cfg["sources"] = cfg["sources"][:1]
    (env.config / "trunk-recorder.json").write_text(json.dumps(cfg))
    with exits("2 SDRs configured but trunk-recorder.json has 1 sources"):
        rc.main()
