// zenfetch: 单次 HTTPS POST 发送器，传输层按 Bun fetch 的形状实现：
//   - TLS：BoringSSL 风格 ClientHello（JA4 t13d1713h1，无 GREASE，仅 ALPN http/1.1，
//     首选 X25519MLKEM768 key share），用 uTLS HelloCustom 复刻；
//   - HTTP/1.1：头顺序对齐 Bun（WebKit 常见头大写在前，其余小写排序，再补 Connection/Host/Accept-Encoding）；
//   - 读取 stdin 的 JSON 请求 {url, headers, body_b64, timeout}，stdout 输出 JSON 响应
//     {status, headers, body_b64} 或 {error}。
//
// 编译参数 GOAMD64=v1 + CGO_ENABLED=0，生成的静态二进制可在无 SSE4.2/AVX 的老 CPU（如 Atom D2550）上运行。
//
// 说明：Bun ClientHello 参数与头顺序参考社区协议调查（opencode2api / Magpie）的公开结论整理。
package main

import (
	"bufio"
	"bytes"
	"compress/flate"
	"compress/gzip"
	"context"
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	utls "github.com/refraction-networking/utls"
)

type request struct {
	URL     string            `json:"url"`
	Headers map[string]string `json:"headers"`
	BodyB64 string            `json:"body_b64"`
	Timeout int               `json:"timeout"`
}

type response struct {
	Status  int               `json:"status"`
	Headers map[string]string `json:"headers"`
	BodyB64 string            `json:"body_b64"`
	Error   string            `json:"error,omitempty"`
}

// bunClientHello 复刻 Bun(1.4.x) 的 BoringSSL ClientHello 参数。
func bunClientHello() *utls.ClientHelloSpec {
	return &utls.ClientHelloSpec{
		TLSVersMin: utls.VersionTLS12,
		TLSVersMax: utls.VersionTLS13,
		CipherSuites: []uint16{
			utls.TLS_AES_128_GCM_SHA256,
			utls.TLS_AES_256_GCM_SHA384,
			utls.TLS_CHACHA20_POLY1305_SHA256,
			utls.TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,
			utls.TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,
			utls.TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,
			utls.TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,
			utls.TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305_SHA256,
			utls.TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305_SHA256,
			utls.TLS_ECDHE_ECDSA_WITH_AES_128_CBC_SHA,
			utls.TLS_ECDHE_RSA_WITH_AES_128_CBC_SHA,
			utls.TLS_ECDHE_ECDSA_WITH_AES_256_CBC_SHA,
			utls.TLS_ECDHE_RSA_WITH_AES_256_CBC_SHA,
			utls.TLS_RSA_WITH_AES_128_GCM_SHA256,
			utls.TLS_RSA_WITH_AES_256_GCM_SHA384,
			utls.TLS_RSA_WITH_AES_128_CBC_SHA,
			utls.TLS_RSA_WITH_AES_256_CBC_SHA,
		},
		CompressionMethods: []uint8{0},
		Extensions: []utls.TLSExtension{
			&utls.SNIExtension{},
			&utls.ExtendedMasterSecretExtension{},
			&utls.RenegotiationInfoExtension{Renegotiation: utls.RenegotiateOnceAsClient},
			&utls.SupportedCurvesExtension{Curves: []utls.CurveID{utls.X25519MLKEM768, utls.X25519, utls.CurveP256, utls.CurveP384}},
			&utls.SupportedPointsExtension{SupportedPoints: []uint8{0}},
			&utls.SessionTicketExtension{},
			&utls.ALPNExtension{AlpnProtocols: []string{"http/1.1"}},
			&utls.StatusRequestExtension{},
			&utls.SignatureAlgorithmsExtension{SupportedSignatureAlgorithms: []utls.SignatureScheme{
				utls.ECDSAWithP256AndSHA256,
				utls.PSSWithSHA256,
				utls.PKCS1WithSHA256,
				utls.ECDSAWithP384AndSHA384,
				utls.PSSWithSHA384,
				utls.PKCS1WithSHA384,
				utls.PSSWithSHA512,
				utls.PKCS1WithSHA512,
				utls.PKCS1WithSHA1,
			}},
			&utls.SCTExtension{},
			&utls.KeyShareExtension{KeyShares: []utls.KeyShare{{Group: utls.X25519MLKEM768}, {Group: utls.X25519}}},
			&utls.PSKKeyExchangeModesExtension{Modes: []uint8{utls.PskModeDHE}},
			&utls.SupportedVersionsExtension{Versions: []uint16{utls.VersionTLS13, utls.VersionTLS12}},
		},
	}
}

// bunCommonHeaders 为 Bun fetch 写出的常见头名称/顺序。
var bunCommonHeaders = []string{
	"Accept", "Accept-Charset", "Accept-Encoding", "Accept-Language", "Authorization", "Cache-Control",
	"Connection", "Content-Encoding", "Content-Language", "Content-Length", "Content-Type", "Cookie", "DNT",
	"Expect", "Host", "If-None-Match", "Keep-Alive", "Last-Event-Id", "Origin", "Pragma",
	"Proxy-Authorization", "Range", "Referer", "Sec-Fetch-Mode", "TE", "Upgrade-Insecure-Requests",
	"User-Agent",
}

func bunRequestHead(method string, u *url.URL, headers map[string]string, body []byte) []byte {
	values := make(map[string]string, len(headers))
	for k, v := range headers {
		lower := strings.ToLower(k)
		switch lower {
		case "host", "connection", "content-length", "transfer-encoding":
			continue
		}
		values[lower] = v
	}
	if values["accept"] == "*/*" {
		delete(values, "accept")
	}
	_, hasAgent := values["user-agent"]
	_, hasAccept := values["accept"]
	_, hasEncoding := values["accept-encoding"]

	var head strings.Builder
	head.WriteString(method + " " + u.RequestURI() + " HTTP/1.1\r\n")
	wroteLength := false
	for _, name := range bunCommonHeaders {
		lower := strings.ToLower(name)
		if lower == "content-length" && body != nil {
			head.WriteString(name + ": " + strconv.Itoa(len(body)) + "\r\n")
			delete(values, lower)
			wroteLength = true
			continue
		}
		if value, ok := values[lower]; ok {
			head.WriteString(name + ": " + value + "\r\n")
			delete(values, lower)
		}
	}
	rest := make([]string, 0, len(values))
	for k := range values {
		rest = append(rest, k)
	}
	sort.Strings(rest)
	for _, name := range rest {
		head.WriteString(name + ": " + values[name] + "\r\n")
	}
	head.WriteString("Connection: keep-alive\r\n")
	if !hasAgent {
		head.WriteString("User-Agent: Bun/1.4.4\r\n")
	}
	if !hasAccept {
		head.WriteString("Accept: */*\r\n")
	}
	host := u.Host
	if u.Scheme == "https" {
		host = strings.TrimSuffix(host, ":443")
	} else {
		host = strings.TrimSuffix(host, ":80")
	}
	head.WriteString("Host: " + host + "\r\n")
	if !hasEncoding {
		head.WriteString("Accept-Encoding: gzip, deflate, br, zstd\r\n")
	}
	if body != nil && !wroteLength {
		head.WriteString("Content-Length: " + strconv.Itoa(len(body)) + "\r\n")
	}
	head.WriteString("\r\n")
	return []byte(head.String())
}

func decodeBody(encoding string, raw []byte) ([]byte, error) {
	switch strings.ToLower(strings.TrimSpace(encoding)) {
	case "", "identity":
		return raw, nil
	case "gzip":
		r, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			return nil, err
		}
		defer r.Close()
		return io.ReadAll(r)
	case "deflate":
		r := flate.NewReader(bytes.NewReader(raw))
		defer r.Close()
		return io.ReadAll(r)
	}
	return raw, nil
}

// resolveAddr 优先 IPv4：部分家庭网络 DNS 返回 IPv6 但无 IPv6 路由，直接拨号会超时。
func resolveAddr(ctx context.Context, host, port string) string {
	ips, err := net.DefaultResolver.LookupIPAddr(ctx, host)
	if err == nil {
		v4, v6 := "", ""
		for _, ip := range ips {
			if ip.IP.To4() != nil && v4 == "" {
				v4 = ip.IP.String()
			}
			if ip.IP.To4() == nil && v6 == "" {
				v6 = ip.IP.String()
			}
		}
		if v4 != "" {
			return net.JoinHostPort(v4, port)
		}
		if v6 != "" {
			return net.JoinHostPort(v6, port)
		}
	}
	return net.JoinHostPort(host, port)
}

func do(req request) response {
	u, err := url.Parse(req.URL)
	if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" {
		return response{Error: "invalid url"}
	}
	body, err := base64.StdEncoding.DecodeString(req.BodyB64)
	if err != nil {
		return response{Error: "invalid body_b64"}
	}
	timeout := time.Duration(req.Timeout) * time.Second
	if timeout <= 0 {
		timeout = 120 * time.Second
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()

	port := u.Port()
	if port == "" {
		if u.Scheme == "https" {
			port = "443"
		} else {
			port = "80"
		}
	}
	dialer := &net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second}
	conn, err := dialer.DialContext(ctx, "tcp", resolveAddr(ctx, u.Hostname(), port))
	if err != nil {
		return response{Error: "dial: " + err.Error()}
	}
	defer conn.Close()

	var rw net.Conn = conn
	if u.Scheme == "https" {
		tlsConn := utls.UClient(conn, &utls.Config{ServerName: u.Hostname(), MinVersion: tls.VersionTLS12}, utls.HelloCustom)
		if err := tlsConn.ApplyPreset(bunClientHello()); err != nil {
			return response{Error: "preset: " + err.Error()}
		}
		if err := tlsConn.HandshakeContext(ctx); err != nil {
			return response{Error: "handshake: " + err.Error()}
		}
		rw = tlsConn
	}

	deadline, _ := ctx.Deadline()
	_ = rw.SetDeadline(deadline)
	var bodyPtr []byte
	if body != nil {
		bodyPtr = body
	}
	head := bunRequestHead("POST", u, req.Headers, bodyPtr)
	if _, err := rw.Write(head); err != nil {
		return response{Error: "write head: " + err.Error()}
	}
	if len(body) > 0 {
		if _, err := rw.Write(body); err != nil {
			return response{Error: "write body: " + err.Error()}
		}
	}

	br := bufio.NewReader(rw)
	resp, err := http.ReadResponse(br, &http.Request{Method: "POST"})
	if err != nil {
		return response{Error: "read response: " + err.Error()}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return response{Error: "read body: " + err.Error()}
	}
	if decoded, err := decodeBody(resp.Header.Get("Content-Encoding"), raw); err == nil {
		raw = decoded
	}
	hdrs := map[string]string{}
	for k, vs := range resp.Header {
		hdrs[k] = strings.Join(vs, ", ")
	}
	return response{Status: resp.StatusCode, Headers: hdrs, BodyB64: base64.StdEncoding.EncodeToString(raw)}
}

func main() {
	in, err := io.ReadAll(os.Stdin)
	if err != nil {
		_ = json.NewEncoder(os.Stdout).Encode(response{Error: "read stdin: " + err.Error()})
		return
	}
	var req request
	if err := json.Unmarshal(in, &req); err != nil {
		_ = json.NewEncoder(os.Stdout).Encode(response{Error: "bad json: " + err.Error()})
		return
	}
	_ = json.NewEncoder(os.Stdout).Encode(do(req))
}
