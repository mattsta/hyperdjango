//! The OpenSSL 3 functions this driver's TLS uses, declared by hand.
//!
//! Declared rather than translated from <openssl/ssl.h>: the driver needs a
//! few dozen stable, exported functions, and translating the headers would add
//! an include-path dependency to every build for no gain. Every name below is
//! an exported FUNCTION of libssl / libcrypto 3.x — the header macros built on
//! them (`SSL_CTX_set_min_proto_version`, `SSL_set_tlsext_host_name`,
//! `EVP_get_digestbynid`) are spelled out here as the calls they expand to,
//! with the control numbers from the 3.x headers.
//!
//! Why OpenSSL and not std.crypto.tls (measured on this host, 16 KiB records):
//! AES-256-GCM 6.5 GB/s through OpenSSL's EVP against 1.77 GiB/s for Zig's
//! std, ChaCha20-Poly1305 1.75 GB/s against 0.50 GiB/s; and the std client has
//! no client certificates (`sslcert`), no ALPN (PostgreSQL 17's direct TLS
//! requires ALPN `postgresql`) and no IP-address SAN check (`verify-full` to an
//! address literal). The project rule is never to hand-roll crypto; OpenSSL is
//! what libpq itself uses, so `sslmode` and friends behave the way libpq's
//! documentation says because the same library decides them.

pub const SSL = opaque {};
pub const SSL_CTX = opaque {};
pub const SSL_METHOD = opaque {};
pub const X509 = opaque {};
pub const X509_STORE = opaque {};
pub const X509_VERIFY_PARAM = opaque {};
pub const X509_LOOKUP = opaque {};
pub const X509_LOOKUP_METHOD = opaque {};
pub const EVP_MD = opaque {};

pub const PasswordCallback = *const fn (buf: [*]u8, size: c_int, rwflag: c_int, userdata: ?*anyopaque) callconv(.c) c_int;

pub extern "ssl" fn TLS_client_method() ?*const SSL_METHOD;
pub extern "ssl" fn SSL_CTX_new(method: *const SSL_METHOD) ?*SSL_CTX;
pub extern "ssl" fn SSL_CTX_free(ctx: *SSL_CTX) void;
pub extern "ssl" fn SSL_CTX_ctrl(ctx: *SSL_CTX, cmd: c_int, larg: c_long, parg: ?*anyopaque) c_long;
pub extern "ssl" fn SSL_CTX_load_verify_locations(ctx: *SSL_CTX, ca_file: ?[*:0]const u8, ca_path: ?[*:0]const u8) c_int;
pub extern "ssl" fn SSL_CTX_set_default_verify_paths(ctx: *SSL_CTX) c_int;
pub extern "ssl" fn SSL_CTX_use_certificate_chain_file(ctx: *SSL_CTX, file: [*:0]const u8) c_int;
pub extern "ssl" fn SSL_CTX_use_PrivateKey_file(ctx: *SSL_CTX, file: [*:0]const u8, kind: c_int) c_int;
pub extern "ssl" fn SSL_CTX_check_private_key(ctx: *const SSL_CTX) c_int;
pub extern "ssl" fn SSL_CTX_set_default_passwd_cb(ctx: *SSL_CTX, cb: ?PasswordCallback) void;
pub extern "ssl" fn SSL_CTX_set_default_passwd_cb_userdata(ctx: *SSL_CTX, userdata: ?*anyopaque) void;
pub extern "ssl" fn SSL_CTX_set_verify(ctx: *SSL_CTX, mode: c_int, cb: ?*const anyopaque) void;
/// Returns 0 on SUCCESS (the inverse of the rest of the API).
pub extern "ssl" fn SSL_CTX_set_alpn_protos(ctx: *SSL_CTX, protos: [*]const u8, len: c_uint) c_int;

pub extern "ssl" fn SSL_new(ctx: *SSL_CTX) ?*SSL;
pub extern "ssl" fn SSL_free(ssl: *SSL) void;
pub extern "ssl" fn SSL_set_fd(ssl: *SSL, fd: c_int) c_int;
pub extern "ssl" fn SSL_connect(ssl: *SSL) c_int;
pub extern "ssl" fn SSL_read_ex(ssl: *SSL, buf: [*]u8, num: usize, read_bytes: *usize) c_int;
pub extern "ssl" fn SSL_peek_ex(ssl: *SSL, buf: [*]u8, num: usize, read_bytes: *usize) c_int;
pub extern "ssl" fn SSL_write_ex(ssl: *SSL, buf: [*]const u8, num: usize, written: *usize) c_int;
pub extern "ssl" fn SSL_shutdown(ssl: *SSL) c_int;
pub extern "ssl" fn SSL_has_pending(ssl: *const SSL) c_int;
pub extern "ssl" fn SSL_get_error(ssl: *const SSL, ret: c_int) c_int;
pub extern "ssl" fn SSL_get_verify_result(ssl: *const SSL) c_long;
pub extern "ssl" fn SSL_get_version(ssl: *const SSL) [*:0]const u8;
pub extern "ssl" fn SSL_get0_alpn_selected(ssl: *const SSL, data: *?[*]const u8, len: *c_uint) void;
pub extern "ssl" fn SSL_ctrl(ssl: *SSL, cmd: c_int, larg: c_long, parg: ?*anyopaque) c_long;
pub extern "ssl" fn SSL_set1_host(ssl: *SSL, hostname: [*:0]const u8) c_int;
pub extern "ssl" fn SSL_get0_param(ssl: *SSL) ?*X509_VERIFY_PARAM;
pub extern "ssl" fn SSL_set_verify(ssl: *SSL, mode: c_int, cb: ?*const anyopaque) void;
pub extern "ssl" fn SSL_get1_peer_certificate(ssl: *const SSL) ?*X509;

pub extern "ssl" fn SSL_CTX_get_cert_store(ctx: *const SSL_CTX) ?*X509_STORE;
pub extern "crypto" fn X509_STORE_add_lookup(store: *X509_STORE, method: *X509_LOOKUP_METHOD) ?*X509_LOOKUP;
pub extern "crypto" fn X509_LOOKUP_file() ?*X509_LOOKUP_METHOD;
pub extern "crypto" fn X509_LOOKUP_hash_dir() ?*X509_LOOKUP_METHOD;
/// The number of CRLs read from `file` (0 on failure). CRLs only: a
/// certificate in the file is not taken as a trust anchor.
pub extern "crypto" fn X509_load_crl_file(lookup: *X509_LOOKUP, file: [*:0]const u8, kind: c_int) c_int;
/// `X509_LOOKUP_add_dir` is this call with X509_L_ADD_DIR.
pub extern "crypto" fn X509_LOOKUP_ctrl(lookup: *X509_LOOKUP, cmd: c_int, argc: ?[*:0]const u8, argl: c_long, ret: ?*?[*:0]u8) c_int;
pub extern "crypto" fn X509_STORE_set_flags(store: *X509_STORE, flags: c_ulong) c_int;
pub extern "crypto" fn X509_VERIFY_PARAM_set1_ip_asc(param: *X509_VERIFY_PARAM, ip: [*:0]const u8) c_int;
pub extern "crypto" fn X509_free(x: *X509) void;
/// The signature's digest (`mdnid`, RSASSA-PSS's from its parameters;
/// NID_undef for Ed25519/Ed448) and key algorithm. 1 when the certificate's
/// signature information is valid.
pub extern "crypto" fn X509_get_signature_info(x: *X509, mdnid: ?*c_int, pknid: ?*c_int, secbits: ?*c_int, flags: ?*u32) c_int;
pub const BIO = opaque {};
pub extern "crypto" fn BIO_new_mem_buf(buf: [*]const u8, len: c_int) ?*BIO;
pub extern "crypto" fn BIO_free(bio: *BIO) c_int;
pub extern "crypto" fn PEM_read_bio_X509(bio: *BIO, x: ?*?*X509, cb: ?PasswordCallback, u: ?*anyopaque) ?*X509;
pub extern "crypto" fn X509_digest(x: *const X509, md: *const EVP_MD, out: [*]u8, len: *c_uint) c_int;
pub extern "crypto" fn X509_verify_cert_error_string(n: c_long) [*:0]const u8;
pub extern "crypto" fn OBJ_nid2sn(nid: c_int) ?[*:0]const u8;
pub extern "crypto" fn EVP_get_digestbyname(name: [*:0]const u8) ?*const EVP_MD;
pub extern "crypto" fn ERR_get_error() c_ulong;
pub extern "crypto" fn ERR_peek_last_error() c_ulong;
pub extern "crypto" fn ERR_error_string_n(e: c_ulong, buf: [*]u8, len: usize) void;
pub extern "crypto" fn ERR_reason_error_string(e: c_ulong) ?[*:0]const u8;
pub extern "crypto" fn ERR_clear_error() void;
pub extern "crypto" fn OpenSSL_version_num() c_ulong;
pub extern "crypto" fn OpenSSL_version(kind: c_int) [*:0]const u8;

// ── control numbers and flag values (openssl/ssl.h, tls1.h, x509_vfy.h) ──
pub const SSL_CTRL_MODE: c_int = 33;
pub const SSL_CTRL_SET_TLSEXT_HOSTNAME: c_int = 55;
pub const SSL_CTRL_SET_MIN_PROTO_VERSION: c_int = 123;
pub const SSL_CTRL_SET_MAX_PROTO_VERSION: c_int = 124;
pub const TLSEXT_NAMETYPE_host_name: c_long = 0;
pub const SSL_MODE_AUTO_RETRY: c_long = 0x4;

pub const TLS1_VERSION: c_long = 0x0301;
pub const TLS1_1_VERSION: c_long = 0x0302;
pub const TLS1_2_VERSION: c_long = 0x0303;
pub const TLS1_3_VERSION: c_long = 0x0304;

pub const SSL_VERIFY_NONE: c_int = 0;
pub const SSL_VERIFY_PEER: c_int = 1;
pub const SSL_FILETYPE_PEM: c_int = 1;

pub const SSL_ERROR_NONE: c_int = 0;
pub const SSL_ERROR_SSL: c_int = 1;
pub const SSL_ERROR_WANT_READ: c_int = 2;
pub const SSL_ERROR_WANT_WRITE: c_int = 3;
pub const SSL_ERROR_SYSCALL: c_int = 5;
pub const SSL_ERROR_ZERO_RETURN: c_int = 6;

pub const X509_V_OK: c_long = 0;
pub const X509_V_FLAG_CRL_CHECK: c_ulong = 0x4;
pub const X509_V_FLAG_CRL_CHECK_ALL: c_ulong = 0x8;
pub const X509_L_ADD_DIR: c_int = 2;
pub const X509_FILETYPE_PEM: c_int = 1;

pub const NID_undef: c_int = 0;
pub const NID_md5: c_int = 4;
pub const NID_sha1: c_int = 64;
pub const NID_sha256: c_int = 672;

pub const OPENSSL_VERSION: c_int = 0;
