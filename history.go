package main

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"time"
)

func (a *Desktop) query(q string, args ...any) ([]M, error) {
	rows, e := a.db.Query(q, args...)
	if e != nil {
		return nil, e
	}
	defer rows.Close()
	keys, e := rows.Columns()
	if e != nil {
		return nil, e
	}
	out := []M{}
	for rows.Next() {
		values := make([]any, len(keys))
		ptrs := make([]any, len(keys))
		for i := range keys {
			ptrs[i] = &values[i]
		}
		if e = rows.Scan(ptrs...); e != nil {
			return nil, e
		}
		m := M{}
		for i, k := range keys {
			m[k] = values[i]
		}
		out = append(out, m)
	}
	return out, rows.Err()
}
func (a *Desktop) history(id int) (M, error) {
	rows, e := a.query("SELECT * FROM snapshots WHERE ?=0 OR id=? ORDER BY id DESC LIMIT 200", id, id)
	if e != nil {
		return nil, e
	}
	cols := "id,rel,model_key,before IS NULL AS was_missing,after IS NULL AS now_missing,before=after AS unchanged"
	if id > 0 {
		cols = "*"
		if len(rows) == 0 {
			return nil, fmt.Errorf("no such snapshot")
		}
	}
	for _, s := range rows {
		files, e := a.query("SELECT "+cols+" FROM files WHERE snapshot_id=? ORDER BY rel", s["id"])
		if e != nil {
			return nil, e
		}
		s["files"] = files
		s["file_count"] = len(files)
	}
	if id > 0 {
		return rows[0], nil
	}
	return M{"snapshots": rows}, nil
}
func (a *Desktop) record(tid, kind, note string, live, writes M) (int64, error) {
	tx, e := a.db.Begin()
	if e != nil {
		return 0, e
	}
	defer tx.Rollback()
	res, e := tx.Exec("INSERT INTO snapshots(created_at,target,kind,note) VALUES(?,?,?,?)", time.Now().UTC().Format(time.RFC3339), tid, kind, note)
	if e != nil {
		return 0, e
	}
	id, e := res.LastInsertId()
	if e != nil {
		return 0, e
	}
	for r, v := range writes {
		if _, e = tx.Exec("INSERT INTO files(snapshot_id,rel,model_key,before,after) VALUES(?,?,?,?,?)", id, r, a.plan[r][0], live[r], v); e != nil {
			return 0, e
		}
	}
	return id, tx.Commit()
}
func (a *Desktop) machine() (string, error) {
	s := a.settings
	if e := validateTarget(s); e != nil {
		return "", e
	}
	if s["access"] == "local" {
		return "this computer", nil
	}
	me, e := remote(s, "whoami", nil)
	if e != nil {
		return "", e
	}
	alias := str(s["ssh_target"])
	user := str(me["user"])
	if name, _, ok := strings.Cut(alias, "@"); ok {
		user = name
	}
	tid := strings.ToLower(strings.Split(str(me["hostname"]), ".")[0])
	if tid == "" {
		return alias, nil
	}
	if user != "" {
		tid = user + "@" + tid
	}
	if tid == alias {
		return tid, nil
	}
	tx, e := a.db.Begin()
	if e != nil {
		return "", e
	}
	defer tx.Rollback()
	for _, table := range []string{"snapshots", "benchmarks", "mtp_prefs", "test_runs", "test_results", "pending_restores"} {
		if _, e = tx.Exec("UPDATE OR IGNORE "+table+" SET target=? WHERE target=?", tid, alias); e != nil {
			return "", e
		}
	}
	if _, e = tx.Exec("DELETE FROM mtp_prefs WHERE target=?", alias); e != nil {
		return "", e
	}
	return tid, tx.Commit()
}
func (a *Desktop) change(tid, path string, b M) (M, error) {
	if (path == "/api/research/apply" || path == "/api/apply" || path == "/api/mtp") && a.target != tid {
		return nil, fmt.Errorf("target changed, scan again")
	}
	if path == "/api/mtp" {
		r := str(b["rel"])
		if obj(a.plan[r][2])["mtp_supported"] != true {
			return nil, fmt.Errorf("MTP unavailable for this model")
		}
		on := b["enabled"] == true
		reason := fmt.Sprintf("Draft MTP enabled: %t", on)
		rows, e := a.query("SELECT created_at,result FROM benchmarks WHERE target=? AND rel=? AND kind='mtp' ORDER BY id DESC LIMIT 1", tid, r)
		if e != nil {
			return nil, e
		}
		if len(rows) > 0 {
			var result M
			json.Unmarshal([]byte(str(rows[0]["result"])), &result)
			reason += ". Measured " + str(rows[0]["created_at"]) + " " + str(result["explanation"])
		}
		_, e = a.db.Exec("INSERT OR REPLACE INTO mtp_prefs(target,rel,enabled,reason) VALUES(?,?,?,?)", tid, r, on, reason)
		return M{"rel": r, "enabled": on, "reason": reason}, e
	}
	live, e := configs(a.settings)
	if e != nil {
		return nil, e
	}
	writes := M{}
	kind := "apply"
	note := "Applied optimized settings"
	switch path {
	case "/api/backup":
		id, e := a.record(tid, "backup", "Manual backup", live, live)
		return M{"snapshot_id": id, "files": len(live)}, e
	case "/api/restore":
		id := int(num(b["snapshot_id"]))
		if id <= 0 {
			return nil, fmt.Errorf("invalid snapshot")
		}
		snap, e := a.history(id)
		if e != nil {
			return nil, e
		}
		if snap["target"] != tid && b["force"] != true {
			return nil, fmt.Errorf("snapshot was taken on %v but connected to %s", snap["target"], tid)
		}
		kind = "restore"
		note = fmt.Sprintf("Restored state before snapshot #%d", id)
		for _, f := range snap["files"].([]M) {
			r := str(f["rel"])
			if str(b["rel"]) == "" || b["rel"] == r {
				if b["setup"] == true && live[r] != f["after"] && live[r] != f["before"] {
					return nil, fmt.Errorf("settings changed since Quick Setup. Review the backup in History before restoring")
				}
				if live[r] != f["before"] {
					writes[r] = f["before"]
				}
			}
		}
	case "/api/research/apply":
		r := str(b["rel"])
		v := obj(a.plan[r][2])
		if v == nil || v["current_text"] != live[r] {
			return nil, fmt.Errorf("settings changed, scan again")
		}
		res, err := a.sdk("/api/research/preview", b)
		if err != nil {
			return nil, err
		}
		if str(res["text"]) == "" || res["text"] != b["preview"] {
			return nil, fmt.Errorf("preview changed, review again")
		}
		writes[r] = res["text"]
		note = "Applied reviewed sampling defaults"
	case "/api/apply":
		if b["setup"] == true {
			if b["target"] != tid {
				return nil, fmt.Errorf("connection changed. Run Quick Setup again")
			}
			if b["scan_id"] != float64(a.scanID) {
				return nil, fmt.Errorf("library was scanned again. Run Quick Setup again")
			}
			note = "Quick Setup"
		}
		if len(list(b["rels"])) == 0 {
			return nil, fmt.Errorf("nothing selected")
		}
		for _, x := range list(b["rels"]) {
			r := str(x)
			v := obj(a.plan[r][2])
			if v == nil || v["current_text"] != live[r] {
				return nil, fmt.Errorf("config changed or missing from scan: %s. Scan again", r)
			}
			if v["proposed_text"] != live[r] {
				writes[r] = v["proposed_text"]
			}
		}
	}
	if len(writes) == 0 {
		return M{"written": []string{}, "message": "Already up to date."}, nil
	}
	return a.commitFiles(tid, kind, note, live, writes)
}
func (a *Desktop) commitFiles(tid, kind, note string, live, writes M) (M, error) {
	id, e := a.record(tid, kind, note, live, writes)
	if e != nil {
		return nil, e
	}
	after, e := writeConfigs(a.settings, writes)
	if e != nil {
		return nil, fmt.Errorf("snapshot #%d saved. Check History: %w", id, e)
	}
	keys, bad := []string{}, []string{}
	for r, v := range writes {
		keys = append(keys, r)
		if after[r] != v {
			bad = append(bad, r)
		}
	}
	sort.Strings(keys)
	return M{"snapshot_id": id, "written": keys, "verify_failed": bad}, nil
}
func (a *Desktop) recoverPending(tid string) ([]string, error) {
	rows, e := a.query("SELECT rel,text FROM pending_restores WHERE target=?", tid)
	if e != nil || len(rows) == 0 {
		return []string{}, e
	}
	live, e := configs(a.settings)
	if e != nil {
		return nil, e
	}
	writes := M{}
	for _, r := range rows {
		writes[str(r["rel"])] = r["text"]
	}
	result, e := a.commitFiles(tid, "restore", "Recovered settings after interrupted test", live, writes)
	if e != nil {
		return nil, e
	}
	if len(result["verify_failed"].([]string)) > 0 {
		return nil, fmt.Errorf("could not verify recovered settings")
	}
	_, e = a.db.Exec("DELETE FROM pending_restores WHERE target=?", tid)
	return result["written"].([]string), e
}
