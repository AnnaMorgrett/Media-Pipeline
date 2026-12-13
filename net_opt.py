#!/usr/bin/env python3
import os
import re
import sys
import json
import time
import socket
import struct
import subprocess

BACKUP_FILE = "/data/local/tmp/net_opt_qmi_backup.json"
UNAVAILABLE = 2147483647
AF_QIPCRTR = 42
QRTR_PORT_CTRL = 0xFFFFFFFE
QRTR_TYPE_NEW_SERVER = 4
QRTR_TYPE_NEW_LOOKUP = 10

QMI_SVC_NAS = 0x03
QMI_NAS_SET_SSP = 0x0033
QMI_NAS_GET_SSP = 0x0034
QMI_NAS_BIND_SUB = 0x0035
QMI_NAS_GET_CELL_INFO = 0x0043
QMI_NAS_INITIATE_ATTACH = 0x0052

FDD_CANDIDATES = [1, 3, 5, 8, 28]
MASK_WCDMA_ONLY = 900      # UMTS|HSDPA|HSUPA|HSPA
MASK_LTE_CA = 266240       # LTE|LTE_CA

BAND_INFO = {
    1:  ("FDD", "2100 MHz"),
    3:  ("FDD", "1800 MHz"),
    5:  ("FDD", "850 MHz"),
    8:  ("FDD", "900 MHz"),
    28: ("FDD", "700 MHz"),
    38: ("TDD", "2600 MHz"),
    40: ("TDD", "2300 MHz"),
    41: ("TDD", "2500 MHz"),
}

def run(cmd):
    try:
        return subprocess.check_output(cmd, shell=True, stderr=subprocess.STDOUT, text=True).strip()
    except subprocess.CalledProcessError as e:
        return e.output.strip()

def apply_and_reattach(client, target_pid, target_sub_id, bands, mode_mask=0x0010):
    # 1. Drop active data bearer + force EMM/RRC detach on target SIM only (non-LPM)
    run("svc data disable")
    client.initiate_attach(target_pid, 0x02)  # 0x02 = DETACH
    run(f"cmd phone set-allowed-network-types-for-users -s {target_sub_id} -r 0 {MASK_WCDMA_ONLY}")
    time.sleep(1.5)

    # 2. Write Temporary (0x00) QMI RAM band lock while detached
    status, err = client.set_temp_ssp(target_pid, bands, mode_mask=mode_mask)
    time.sleep(0.3)

    # 3. Re-enable LTE + initiate fresh EMM attach on locked band(s)
    run(f"cmd phone set-allowed-network-types-for-users -s {target_sub_id} -r 0 {MASK_LTE_CA}")
    client.initiate_attach(target_pid, 0x01)  # 0x01 = ATTACH
    run("svc data enable")
    time.sleep(3.0)
    return status, err

def earfcn_to_band(earfcn):
    if earfcn is None: return None
    if 0 <= earfcn <= 599: return 1
    if 1200 <= earfcn <= 1949: return 3
    if 2400 <= earfcn <= 2649: return 5
    if 3450 <= earfcn <= 3799: return 8
    if 9210 <= earfcn <= 9659: return 28
    if 37750 <= earfcn <= 38249: return 38
    if 38650 <= earfcn <= 39649: return 40
    if 39650 <= earfcn <= 41589: return 41
    return None

def extract_blocks(text, prefix="CellInfoLte:{"):
    blocks = []
    start = 0
    while True:
        idx = text.find(prefix, start)
        if idx == -1:
            break
        depth = 0
        for i in range(idx + len(prefix) - 1, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(text[idx:i+1])
                    start = i + 1
                    break
        else:
            break
    return blocks

def get_int(pattern, text):
    m = re.search(pattern, text)
    if not m:
        return None
    val = int(m.group(1))
    return None if val >= UNAVAILABLE or val <= -UNAVAILABLE else val

def score_cell(cell):
    band = cell["band"]
    duplex, _ = BAND_INFO.get(band, ("UNK", ""))
    score = 0.0
    if duplex == "FDD":
        score += 30.0
    elif duplex == "TDD":
        score += 5.0

    if cell["rssnr"] is not None:
        score += max(0.0, min(40.0, (cell["rssnr"] + 5) * 2.0))
    else:
        score += 15.0

    if cell["rsrq"] is not None:
        score += max(0.0, min(30.0, (cell["rsrq"] + 20) * 2.0))

    if cell["rsrp"] is not None:
        score += max(0.0, min(25.0, (cell["rsrp"] + 120) * 0.5))

    bw = cell["bw"]
    if bw is not None:
        if bw >= 20000: score += 10.0
        elif bw >= 15000: score += 7.0
        elif bw >= 10000: score += 4.0

    if cell["ta"] is not None:
        if cell["ta"] <= 2: score += 6.0
        elif cell["ta"] <= 6: score += 2.0
        elif cell["ta"] >= 15: score -= 10.0

    return round(score, 1)

def decode_band_mask(mask):
    return [b for b in range(1, 65) if mask & (1 << (b - 1))]

def encode_band_mask(bands):
    mask = 0
    for b in bands:
        if 1 <= b <= 64:
            mask |= (1 << (b - 1))
    return mask

class QmiNasClient:
    def __init__(self):
        try:
            os.setgroups([0, 1001, 3004, 3005])
        except Exception:
            pass
        self.sock = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
        self.sock.settimeout(2.0)
        self.own_node, _ = self.sock.getsockname()
        self.sock.bind((self.own_node, 0))
        self.txn_id = 1
        self.nas_addr = self._lookup_nas()

    def _lookup_nas(self):
        pkt = struct.pack("<IIIII", QRTR_TYPE_NEW_LOOKUP, QMI_SVC_NAS, 0, 0, 0)
        self.sock.sendto(pkt, (self.own_node, QRTR_PORT_CTRL))
        found = None
        while True:
            try:
                data, _ = self.sock.recvfrom(2048)
            except socket.timeout:
                break
            if len(data) < 20:
                continue
            cmd, svc, inst, node, port = struct.unpack("<IIIII", data[:20])
            if cmd == QRTR_TYPE_NEW_SERVER:
                if svc == 0 and node == 0 and port == 0:
                    break
                if svc == QMI_SVC_NAS:
                    found = (node, port)
        return found

    def request(self, msg_id, tlvs=b""):
        if not self.nas_addr:
            raise RuntimeError("QMI NAS service not found on QRTR node.")
        tid = self.txn_id
        self.txn_id = (self.txn_id % 0xFFFE) + 1
        hdr = struct.pack("<BHHH", 0x00, tid, msg_id, len(tlvs))
        node, port = self.nas_addr
        self.sock.sendto(hdr + tlvs, (node, port))

        while True:
            data, _ = self.sock.recvfrom(4096)
            if len(data) < 7:
                continue
            flags, r_tid, r_msg, r_len = struct.unpack("<BHHH", data[:7])
            if (flags & 0x02) and r_tid == tid and r_msg == msg_id:
                return self._parse_tlvs(data[7:7 + r_len])

    @staticmethod
    def _parse_tlvs(buf):
        out = {}
        i = 0
        while i + 3 <= len(buf):
            t, l = struct.unpack("<BH", buf[i:i+3])
            out[t] = buf[i+3:i+3+l]
            i += 3 + l
        return out

    def bind_sub(self, sub_index):
        tlv = struct.pack("<BHB", 0x01, 1, sub_index)
        return self.request(QMI_NAS_BIND_SUB, tlv)

    def initiate_attach(self, sub_index, action):
        try:
            self.bind_sub(sub_index)
            tlv = struct.pack("<BHB", 0x01, 1, action)
            return self.request(QMI_NAS_INITIATE_ATTACH, tlv)
        except Exception:
            return {}

    def get_ssp(self, sub_index):
        self.bind_sub(sub_index)
        tlvs = self.request(QMI_NAS_GET_SSP)
        res = {}
        if 0x02 in tlvs and len(tlvs[0x02]) >= 4:
            res["status"], res["error"] = struct.unpack("<HH", tlvs[0x02][:4])
        if 0x11 in tlvs and len(tlvs[0x11]) >= 2:
            res["mode_mask"] = struct.unpack("<H", tlvs[0x11][:2])[0]
        if 0x15 in tlvs and len(tlvs[0x15]) >= 8:
            mask = struct.unpack("<Q", tlvs[0x15][:8])[0]
            res["lte_mask"] = mask
            res["lte_bands"] = decode_band_mask(mask)
        elif 0x22 in tlvs and len(tlvs[0x22]) >= 8:
            mask = struct.unpack("<Q", tlvs[0x22][:8])[0]
            res["lte_mask"] = mask
            res["lte_bands"] = decode_band_mask(mask)
        return res

    def get_modem_cells(self, sub_index):
        cells = []
        try:
            self.bind_sub(sub_index)
            tlvs = self.request(QMI_NAS_GET_CELL_INFO)
            if 0x13 in tlvs and len(tlvs[0x13]) >= 19:
                buf = tlvs[0x13]
                earfcn, _ = struct.unpack("<HH", buf[10:14])
                n_cells = buf[18]
                band = earfcn_to_band(earfcn)
                off = 19
                for _ in range(n_cells):
                    if off + 10 > len(buf):
                        break
                    pci, rsrq10, rsrp10, _, _ = struct.unpack("<Hhhhh", buf[off:off+10])
                    off += 10
                    if band:
                        cells.append({
                            "reg": "Modem-In", "band": band, "earfcn": earfcn, "bw": None,
                            "rsrp": round(rsrp10 / 10.0), "rsrq": round(rsrq10 / 10.0),
                            "rssnr": None, "ta": None, "pci": pci
                        })
            if 0x14 in tlvs and len(tlvs[0x14]) >= 2:
                buf = tlvs[0x14]
                n_freqs = buf[1]
                off = 2
                for _ in range(n_freqs):
                    if off + 6 > len(buf):
                        break
                    earfcn, _, _, _, n_cells = struct.unpack("<HBBBB", buf[off:off+6])
                    off += 6
                    band = earfcn_to_band(earfcn)
                    for _ in range(n_cells):
                        if off + 10 > len(buf):
                            break
                        pci, rsrq10, rsrp10, _, _ = struct.unpack("<Hhhhh", buf[off:off+10])
                        off += 10
                        if band:
                            cells.append({
                                "reg": "Modem-X", "band": band, "earfcn": earfcn, "bw": None,
                                "rsrp": round(rsrp10 / 10.0), "rsrq": round(rsrq10 / 10.0),
                                "rssnr": None, "ta": None, "pci": pci
                            })
        except Exception:
            pass
        return cells

    def set_temp_ssp(self, sub_index, bands, mode_mask=0x0010):
        self.bind_sub(sub_index)
        band_mask = encode_band_mask(bands) if bands else 0xFFFFFFFFFFFFFFFF
        base_tlvs = (
            struct.pack("<BHH", 0x11, 2, mode_mask) +
            struct.pack("<BHQ", 0x15, 8, band_mask) +
            struct.pack("<BHB", 0x17, 1, 0x00)  # 0x00 = TEMPORARY (RAM only, resets on reboot)
        )
        ext_tlv = struct.pack("<BHQQQQ", 0x22, 32, band_mask, 0, 0, 0)

        resp = self.request(QMI_NAS_SET_SSP, base_tlvs + ext_tlv)
        st, err = struct.unpack("<HH", resp[0x02][:4]) if (0x02 in resp and len(resp[0x02]) >= 4) else (-1, -1)
        if st != 0:
            resp = self.request(QMI_NAS_SET_SSP, base_tlvs)
            st, err = struct.unpack("<HH", resp[0x02][:4]) if (0x02 in resp and len(resp[0x02]) >= 4) else (-1, -1)
        return st, err

    def close(self):
        self.sock.close()

def scan_telephony(qmi_client=None, quiet=False):
    dump = run("dumpsys telephony.registry")
    data_sub = run("settings get global multi_sim_data_call")
    if not quiet:
        print(f"=== NETWORK SCAN (Active Data SubId: {data_sub}) ===\n")

    phone_sections = re.split(r'(?=Phone Id=\d+)', dump)
    recommendations = {}

    for sec in phone_sections:
        m_pid = re.match(r'Phone Id=(\d+)', sec)
        if not m_pid:
            continue
        pid = int(m_pid.group(1))
        m_sub = re.search(r'mSubId\s*=\s*(\d+)', sec)
        sub_id = int(m_sub.group(1)) if m_sub else (pid + 1)
        m_op = re.search(r'mAlphaLong=([^\s,}]+)', sec)
        op_name = m_op.group(1) if m_op else "Unknown"
        m_man = re.search(r'mIsManualSelection=(true|false)', sec)
        sel_mode = "MANUAL" if (m_man and m_man.group(1) == "true") else "AUTO"
        sig_snr = get_int(r'CellSignalStrengthLte:.*?rssnr\s*=\s*(-?\d+)', sec)

        if not quiet:
            print(f"[SIM {pid + 1} | Phone Id={pid} | SubId={sub_id}] Carrier: {op_name} | Selection: {sel_mode}")
        blocks = extract_blocks(sec, "CellInfoLte:{")
        parsed_cells = []
        seen_keys = set()

        for b in blocks:
            reg = "ACTIVE" if "mRegistered=YES" in b else "Neighbor"
            earfcn = get_int(r'mEarfcn\s*=\s*(\d+)', b)
            band_match = re.search(r'mBands\s*=\s*\[(\d+)', b)
            band = int(band_match.group(1)) if band_match else earfcn_to_band(earfcn)
            bw = get_int(r'mBandwidth\s*=\s*(\d+)', b)
            rsrp = get_int(r'rsrp\s*=\s*(-?\d+)', b)
            rsrq = get_int(r'rsrq\s*=\s*(-?\d+)', b)
            rssnr = get_int(r'rssnr\s*=\s*(-?\d+)', b)
            if rssnr is None and reg == "ACTIVE":
                rssnr = sig_snr
            ta = get_int(r'ta\s*=\s*(\d+)', b)
            pci = get_int(r'mPci\s*=\s*(\d+)', b)

            cell = {
                "reg": reg, "band": band, "earfcn": earfcn, "bw": bw,
                "rsrp": rsrp, "rsrq": rsrq, "rssnr": rssnr, "ta": ta, "pci": pci
            }
            cell["score"] = score_cell(cell)
            parsed_cells.append(cell)
            if band and pci is not None:
                seen_keys.add((band, pci))

        if qmi_client and pid == 0:
            for mc in qmi_client.get_modem_cells(pid):
                if (mc["band"], mc["pci"]) not in seen_keys:
                    mc["score"] = score_cell(mc)
                    parsed_cells.append(mc)
                    seen_keys.add((mc["band"], mc["pci"]))

        if not parsed_cells:
            if not quiet:
                print("  No LTE cells detected.\n")
            continue

        parsed_cells.sort(key=lambda x: x["score"], reverse=True)
        if not quiet:
            for c in parsed_cells:
                duplex, freq = BAND_INFO.get(c["band"], ("?", "?"))
                bw_str = f"{c['bw']//1000}MHz" if c["bw"] else "?MHz"
                ch_str = str(c["earfcn"]) if c["earfcn"] is not None else "N/A"
                snr_str = f"{c['rssnr']}dB" if c["rssnr"] is not None else "N/A"
                ta_str = str(c["ta"]) if c["ta"] is not None else "N/A"
                print(
                    f"  - [{c['reg']:8}] B{c['band']} ({freq} {duplex}, {bw_str}, ch:{ch_str}) | "
                    f"RSRP:{c['rsrp']} RSRQ:{c['rsrq']} SNR:{snr_str} TA:{ta_str} -> Game Score: {c['score']}"
                )

        best = parsed_cells[0]
        recommendations[pid] = {"sub_id": sub_id, "best": best, "cells": parsed_cells}
        if not quiet:
            print(f"  => Top Recommendation SIM {pid + 1}: Band {best['band']} (Score {best['score']})\n")

    return recommendations

def query_qmi_status(client):
    print("=== MODEM QMI NAS STATUS (RAM) ===")
    for sim_idx in (0, 1):
        info = client.get_ssp(sim_idx)
        bands = info.get("lte_bands", [])
        band_str = "All Bands (Default)" if len(bands) > 15 else str(bands)
        print(
            f"  - SIM {sim_idx + 1} (QMI Sub {sim_idx}): status={info.get('status')} err={info.get('error')} | "
            f"Mode={hex(info.get('mode_mask', 0))} | Bands={band_str}"
        )
    print()

def save_initial_backup(client):
    if os.path.exists(BACKUP_FILE):
        return
    backup = {}
    for sim_idx in (0, 1):
        info = client.get_ssp(sim_idx)
        if info.get("status") == 0:
            backup[str(sim_idx)] = {
                "mode_mask": info.get("mode_mask", 0x0010),
                "lte_mask": info.get("lte_mask", 0xFFFFFFFFFFFFFFFF),
            }
    if backup:
        with open(BACKUP_FILE, "w") as f:
            json.dump(backup, f)

def apply_lock(client, sim_num=None, custom_bands=None):
    save_initial_backup(client)
    data_sub = int(run("settings get global multi_sim_data_call") or "2")
    target_pid = (sim_num - 1) if sim_num is not None else 1

    recs = scan_telephony(client, quiet=True)
    if sim_num is None:
        for pid, info in recs.items():
            if info["sub_id"] == data_sub:
                target_pid = pid
                break
    target_sub_id = recs.get(target_pid, {}).get("sub_id", data_sub)

    if custom_bands:
        bands = custom_bands
    else:
        cur_info = client.get_ssp(target_pid)
        cur_bands = cur_info.get("lte_bands", [])
        active_band = recs.get(target_pid, {}).get("best", {}).get("band")

        if len(cur_bands) == 1 or active_band == 40 or active_band is None:
            print("=== SCANNING LOCAL FDD CANDIDATES ===")
            apply_and_reattach(client, target_pid, target_sub_id, FDD_CANDIDATES, mode_mask=0x0010)
            recs = scan_telephony(client, quiet=False)
        else:
            recs = scan_telephony(client, quiet=False)

        fdd_cells = [c for c in recs.get(target_pid, {}).get("cells", []) if c["band"] in FDD_CANDIDATES]
        bands = [fdd_cells[0]["band"]] if fdd_cells else [1]

    print(f"=== APPLYING TEMPORARY RAM BAND LOCK (SIM {target_pid + 1} [SubId={target_sub_id}] -> Band {bands}) ===")
    status, err = apply_and_reattach(client, target_pid, target_sub_id, bands, mode_mask=0x0010)
    print(f"  - QMI NAS Set SSP Response : status={status}, error={err} ({'SUCCESS' if status == 0 else 'REJECTED'})")

    if status == 0:
        verify = client.get_ssp(target_pid)
        print(f"  - Verified RAM Lock        : Mode={hex(verify.get('mode_mask', 0))} | Active Bands={verify.get('lte_bands')}")
    print("  - Done (resets automatically on reboot). Checking active cell:\n")
    scan_telephony(client, quiet=False)

def reset_qmi_lock(client):
    print("=== RESETTING TEMPORARY BAND LOCK TO DEFAULT ===")
    backup = {}
    if os.path.exists(BACKUP_FILE):
        with open(BACKUP_FILE) as f:
            backup = json.load(f)

    recs = scan_telephony(client, quiet=True)
    for sim_idx in (0, 1):
        saved = backup.get(str(sim_idx), {})
        orig_mode = saved.get("mode_mask", 0x0010)
        orig_bands = decode_band_mask(saved["lte_mask"]) if "lte_mask" in saved else None
        sid = recs.get(sim_idx, {}).get("sub_id", sim_idx + 1)

        run(f"cmd phone set-allowed-network-types-for-users -s {sid} -r 0 reset")
        client.initiate_attach(sim_idx, 0x02)
        status, err = client.set_temp_ssp(sim_idx, orig_bands, mode_mask=orig_mode)
        client.initiate_attach(sim_idx, 0x01)
        time.sleep(0.2)
        print(f"  - SIM {sim_idx + 1}: status={status}, error={err}")

    if os.path.exists(BACKUP_FILE):
        os.remove(BACKUP_FILE)

    run("svc data enable")
    print("  - All bands and network types restored to default.\n")

if __name__ == "__main__":
    if os.geteuid() != 0:
        print("Run via: netopt [scan | game | lock [<sim>] <band1,band2> | reset]")
        sys.exit(1)

    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    qmi = QmiNasClient()
    try:
        if cmd == "scan":
            scan_telephony(qmi)
            query_qmi_status(qmi)
        elif cmd == "game":
            apply_lock(qmi)
        elif cmd == "lock":
            if len(sys.argv) == 3:
                sim = None
                b_list = [int(x.strip()) for x in sys.argv[2].split(",") if x.strip()]
            elif len(sys.argv) >= 4:
                sim = int(sys.argv[2])
                b_list = [int(x.strip()) for x in sys.argv[3].split(",") if x.strip()]
            else:
                sim = None
                b_list = [1]
            apply_lock(qmi, sim_num=sim, custom_bands=b_list)
        elif cmd == "reset":
            reset_qmi_lock(qmi)
        else:
            print("Usage: netopt [scan | game | lock [<sim>] <band1,band2> | reset]")
    finally:
        qmi.close()
