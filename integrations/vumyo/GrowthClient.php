<?php
declare(strict_types=1);

/**
 * Framework-independent PHP client for VUMYO/Laravel or another PHP application.
 * Instantiate with the selected business's server-stored scoped credential.
 * Never share one tenant's token with a different VUMYO business workspace.
 */
final class GrowthClient
{
    private string $baseUrl;
    private string $token;

    public function __construct(string $baseUrl, string $token)
    {
        $url = parse_url($baseUrl);
        $scheme = $url['scheme'] ?? '';
        $host = $url['host'] ?? '';
        if (isset($url['user']) || isset($url['pass']) || isset($url['query']) || isset($url['fragment']) ||
            !($scheme === 'https' || ($scheme === 'http' && in_array($host, ['localhost', '127.0.0.1', '::1'], true)))) {
            throw new InvalidArgumentException('Use an HTTPS service URL or loopback HTTP URL');
        }
        if ($token === '' || preg_match('/[\r\n]/', $token)) {
            throw new InvalidArgumentException('A bearer credential is required');
        }
        $this->baseUrl = rtrim($baseUrl, '/');
        $this->token = $token;
    }

    public function call(string $operation, array $arguments = []): array
    {
        if (!preg_match('/^[a-z][a-z0-9_]{1,79}$/', $operation)) {
            throw new InvalidArgumentException('Invalid operation name');
        }
        $handle = curl_init($this->baseUrl . '/v1/tools/' . $operation);
        if ($handle === false) {
            throw new RuntimeException('Could not initialize the HTTP client');
        }
        curl_setopt_array($handle, [
            CURLOPT_POST => true,
            CURLOPT_POSTFIELDS => json_encode((object) $arguments, JSON_THROW_ON_ERROR),
            CURLOPT_HTTPHEADER => ['Content-Type: application/json', 'Authorization: Bearer ' . $this->token],
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_FOLLOWLOCATION => false,
            CURLOPT_CONNECTTIMEOUT => 10,
            CURLOPT_TIMEOUT => 30,
        ]);
        $body = curl_exec($handle);
        $status = (int) curl_getinfo($handle, CURLINFO_RESPONSE_CODE);
        curl_close($handle);
        if ($body === false) {
            throw new RuntimeException('Growth OS network request failed; do not blindly retry a mutation');
        }
        $result = json_decode($body, true, 512, JSON_THROW_ON_ERROR);
        if ($status < 200 || $status >= 300) {
            $code = $result['error']['code'] ?? 'request_failed';
            throw new RuntimeException('Growth OS rejected request: ' . $code, $status);
        }
        return $result;
    }
}
