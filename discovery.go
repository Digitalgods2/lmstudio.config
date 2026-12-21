package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

var httpClient = &http.Client{Timeout: 3 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }, Transport: &http.Transport{DialContext: (&net.Dialer{Timeout: 400 * time.Millisecond}).DialContext, DisableKeepAlives: true}}

func identify(base string) M {
	for _, ver := range []string{"v1", "v0"} {
		r, e := httpClient.Get(base + "/api/" + ver + "/models")
		if e != nil {
			continue
		}
		var data M
		e = json.NewDecoder(io.LimitReader(r.Body, 32<<20)).Decode(&data)
		r.Body.Close()
		if e != nil || r.StatusCode != 200 {
			continue
		}
		rows := list(data["models"])
		if ver == "v0" {
			rows = list(data["data"])
		}
		if rows == nil {
			continue
		}
		loaded := []string{}
		for _, x := range rows {
			m := obj(x)
			if len(list(m["loaded_instances"])) > 0 {
				loaded = append(loaded, str(m["key"]))
			} else if m["state"] == "loaded" {
				loaded = append(loaded, str(m["id"]))
			}
		}
		return M{"url": base, "model_count": len(rows), "loaded": loaded, "api": ver}
	}
	return nil
}
func connection(s M) M {
	u, e := url.Parse(str(s["lmstudio_url"]))
	var h M
	if e == nil {
		if u.Port() == "" {
			u.Host = net.JoinHostPort(u.Hostname(), "1234")
		}
		h = identify(u.Scheme + "://" + u.Host)
	}
	if h == nil {
		h = M{"error": "No LM Studio server answered"}
	}
	p, e := probe(s)
	if e != nil {
		p = M{"error": e.Error()}
	} else {
		p["config_count"] = len(obj(p["configs"]))
		for _, key := range []string{"configs", "models", "lms_ls", "hub"} {
			delete(p, key)
		}
	}
	return M{"http": h, "files": p}
}
func discover(s M) (M, error) {
	ports := []int{}
	for _, p := range strings.Fields(strings.ReplaceAll(str(s["discovery_ports"]), ",", " ")) {
		n, e := strconv.Atoi(p)
		if e != nil || n < 1 || n > 65535 {
			return nil, fmt.Errorf("invalid discovery port")
		}
		ports = append(ports, n)
	}
	if len(ports) == 0 {
		ports = []int{1234}
	}
	local := map[string]bool{"127.0.0.1": true}
	hosts := map[string]bool{"127.0.0.1": true}
	addrs, _ := net.InterfaceAddrs()
	for _, addr := range addrs {
		ip, _, _ := net.ParseCIDR(addr.String())
		ip = ip.To4()
		if ip == nil || !ip.IsPrivate() {
			continue
		}
		local[ip.String()] = true
		for i := 1; i <= 254; i++ {
			ip[3] = byte(i)
			hosts[ip.String()] = true
		}
	}
	type endpoint struct {
		host string
		port int
	}
	ch := make(chan endpoint)
	var wg sync.WaitGroup
	var mu sync.Mutex
	all := []M{}
	for i := 0; i < 128; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for p := range ch {
				f := identify(fmt.Sprintf("http://%s:%d", p.host, p.port))
				if f == nil {
					continue
				}
				f["local"] = local[p.host]
				f["host"] = p.host
				f["port"] = p.port
				f["ssh_host"] = p.host
				names, _ := net.LookupAddr(p.host)
				candidates := strings.Split(str(s["ssh_target"]), "@")
				candidates = candidates[len(candidates)-1:]
				if len(names) > 0 {
					name := strings.TrimSuffix(names[0], ".")
					f["name"] = name
					candidates = append(candidates, strings.ToLower(strings.Split(name, ".")[0])+".local", name)
				}
				if !local[p.host] {
				outer:
					for _, name := range candidates {
						if name == "" {
							continue
						}
						ips, _ := net.LookupHost(name)
						for _, ip := range ips {
							if ip == p.host {
								f["ssh_host"] = name
								break outer
							}
						}
					}
				}
				mu.Lock()
				all = append(all, f)
				mu.Unlock()
			}
		}()
	}
	for h := range hosts {
		for _, p := range ports {
			ch <- endpoint{h, p}
		}
	}
	close(ch)
	wg.Wait()
	loop := map[any]bool{}
	for _, f := range all {
		if f["host"] == "127.0.0.1" {
			loop[f["port"]] = true
		}
	}
	found := []M{}
	for _, f := range all {
		if f["host"] == "127.0.0.1" || f["local"] != true || !loop[f["port"]] {
			found = append(found, f)
		}
	}
	sort.Slice(found, func(i, j int) bool {
		if found[i]["local"] != found[j]["local"] {
			return found[i]["local"] == true
		}
		return str(found[i]["host"]) < str(found[j]["host"])
	})
	return M{"found": found, "ports": ports, "scanned_hosts": len(hosts)}, nil
}
