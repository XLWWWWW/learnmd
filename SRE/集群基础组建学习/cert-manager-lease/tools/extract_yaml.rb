#!/usr/bin/env ruby
# 从 ../evidence/ 的 2026-10-19 快照中抽取 cert-manager 续期链路相关对象，
# 生成 ../yaml/ 下的单对象 YAML。只做“挑选 + 去 managedFields + 加头注释”，
# 不修改 status / spec，便于和原始证据对照。
require "yaml"
require "date"
require "fileutils"

ROOT = File.expand_path("..", __dir__)
EVID = File.expand_path("../evidence", ROOT)
OUT  = File.join(ROOT, "yaml")
FileUtils.mkdir_p(OUT)

# [源文件, kind, namespace, name, 输出文件]
WANTED = [
  ["workloads.yaml",    "Deployment", "cert-manager", "cert-manager",              "deployment-cert-manager.yaml"],
  ["workloads.yaml",    "Deployment", "cert-manager", "cert-manager-cainjector",   "deployment-cert-manager-cainjector.yaml"],
  ["workloads.yaml",    "Deployment", "cert-manager", "cert-manager-webhook",      "deployment-cert-manager-webhook.yaml"],
  ["workloads.yaml",    "Deployment", "cert-manager", "acmedns",                   "deployment-acmedns.yaml"],
  ["workloads.yaml",    "Deployment", "cert-manager", "acmedns-coredns",           "deployment-acmedns-coredns.yaml"],
  ["services.yaml",     "Service",    "cert-manager", "acmedns",                   "service-acmedns.yaml"],
  ["services.yaml",     "Service",    "cert-manager", "acmedns-coredns",           "service-acmedns-coredns.yaml"],
  ["services.yaml",     "Service",    "cert-manager", "cert-manager",              "service-cert-manager.yaml"],
  ["services.yaml",     "Service",    "cert-manager", "cert-manager-webhook",      "service-cert-manager-webhook.yaml"],
  ["traefik-routes.yaml", "IngressRouteUDP", "cert-manager", "acmedns",            "ingressrouteudp-acmedns.yaml"],
  ["cm-cert-manager.yaml", "ConfigMap", "cert-manager", "acmedns",                 "configmap-acmedns.yaml"],
  ["cm-cert-manager.yaml", "ConfigMap", "cert-manager", "acmedns-coredns",         "configmap-acmedns-coredns.yaml"],
]

def load_items(path)
  doc = YAML.safe_load(File.read(path), permitted_classes: [Date, Time], aliases: true)
  doc["items"] || [doc]
end

def find_item(items, kind, ns, name)
  items.find do |o|
    o["kind"] == kind &&
      o.dig("metadata", "name") == name &&
      (ns.nil? ? true : o.dig("metadata", "namespace") == ns)
  end
end

WANTED.each do |src, kind, ns, name, out|
  items = load_items(File.join(EVID, src))
  obj = find_item(items, kind, ns, name)
  abort("NOT FOUND: #{kind}/#{ns}/#{name} in #{src}") unless obj
  obj["metadata"]&.delete("managedFields")
  body = YAML.dump(obj).sub(/\A---\s*\n/, "")
  header = <<~HDR
    # source: evidence/#{src} (kubectl get -o yaml 快照，采集于 2026-10-19)
    # object: #{kind} #{ns ? "#{ns}/" : ""}#{name}
    # note: 保留 snapshot 时的 status；managedFields 已去除；未做其他裁剪。
  HDR
  File.write(File.join(OUT, out), header + body)
  puts "wrote #{out}"
end

# Certificates + ClusterIssuers：整份复制，单独保留以便阅读。
cert_doc = YAML.safe_load(File.read(File.join(EVID, "certificates.yaml")), permitted_classes: [Date, Time], aliases: true)
certs = (cert_doc["items"] || [cert_doc]).select { |o| o["kind"] == "Certificate" }
issuers = (cert_doc["items"] || [cert_doc]).select { |o| o["kind"] == "ClusterIssuer" }
certs.each do |o|
  o["metadata"]&.delete("managedFields")
  fname = "certificate-#{o.dig('metadata', 'namespace')}-#{o.dig('metadata', 'name')}.yaml"
  File.write(File.join(OUT, fname),
             "# source: evidence/certificates.yaml (2026-10-19 快照)\n" \
             "# object: Certificate #{o.dig('metadata', 'namespace')}/#{o.dig('metadata', 'name')}\n" \
             "# note: status 为快照当时状态，可能已过期。\n" + YAML.dump(o).sub(/\A---\s*\n/, ""))
  puts "wrote #{fname}"
end
issuers.each do |o|
  o["metadata"]&.delete("managedFields")
  fname = "clusterissuer-#{o.dig('metadata', 'name')}.yaml"
  File.write(File.join(OUT, fname),
             "# source: evidence/certificates.yaml (2026-10-19 快照)\n" \
             "# object: ClusterIssuer #{o.dig('metadata', 'name')}\n" \
             "# note: status.acme.uri 是 ACME 账号注册结果。\n" + YAML.dump(o).sub(/\A---\s*\n/, ""))
  puts "wrote #{fname}"
end

# 两个 webhook 配置：caBundle 是 cainjector 注入的超长 base64，阅读价值低，用占位符替换。
%w[MutatingWebhookConfiguration ValidatingWebhookConfiguration].each do |kind|
  items = load_items(File.join(EVID, "webhooks.yaml"))
  obj = items.find { |o| o["kind"] == kind && o.dig("metadata", "name") == "cert-manager-webhook" }
  next unless obj
  obj["metadata"]&.delete("managedFields")
  Array(obj["webhooks"]).each do |w|
    if w.dig("clientConfig", "caBundle")
      w["clientConfig"]["caBundle"] = "<omitted: cainjector 注入的 CA bundle，原始值见 evidence/webhooks.yaml>"
    end
  end
  fname = kind == "MutatingWebhookConfiguration" ? "mutatingwebhook-cert-manager.yaml" : "validatingwebhook-cert-manager.yaml"
  File.write(File.join(OUT, fname),
             "# source: evidence/webhooks.yaml (2026-10-19 快照)\n" \
             "# object: #{kind} cert-manager-webhook\n" \
             "# note: clientConfig.caBundle 已替换为占位符（由 cainjector 注入）。\n" + YAML.dump(obj).sub(/\A---\s*\n/, ""))
  puts "wrote #{fname}"
end
