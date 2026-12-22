package com.f1993yan.openInvest

import com.f1993yan.openInvest.network.SyncEndpointPolicy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SyncClientPolicyTest {

    @Test
    fun learnedEndpointPolicyEnforcesStrictRfc1918AndTailscaleForHttpAndHttps() {
        val allowed = listOf(
            "http://10.0.0.5:8766",
            "https://10.0.0.5:8766",
            "http://172.16.0.5:8766",
            "https://172.31.255.254:8766",
            "http://192.168.1.10:8766",
            "https://192.168.1.10:8766",
            "http://100.88.1.2:8766",
            "https://100.88.1.2:8766"
        )
        allowed.forEach { url ->
            assertTrue("Expected allowed: $url", SyncEndpointPolicy.isSafeLearnedEndpoint(url))
        }

        val rejected = listOf(
            "http://127.0.0.1:8766",
            "https://127.0.0.1:8766",
            "http://169.254.1.1:8766",
            "https://169.254.1.1:8766",
            "http://192.0.2.1:8766",
            "https://192.0.2.1:8766",
            "http://8.8.8.8:8766",
            "https://8.8.8.8:8766",
            "https://evil.example.com:8766",
            "http://evil.example.com:8766",
            "ftp://192.168.1.10:8766"
        )
        rejected.forEach { url ->
            assertFalse("Expected rejected: $url", SyncEndpointPolicy.isSafeLearnedEndpoint(url))
        }
    }

    @Test
    fun configuredEndpointDistinguishesUserEndpointsFromLearnedFallback() {
        val primary = "http://192.168.1.100:8766"
        val backup = "http://100.88.1.2:8766"

        assertTrue(SyncEndpointPolicy.isConfiguredEndpoint("192.168.1.100", primary, backup))
        assertTrue(SyncEndpointPolicy.isConfiguredEndpoint("http://192.168.1.100:8766/", primary, backup))
        assertTrue(SyncEndpointPolicy.isConfiguredEndpoint("http://100.88.1.2:8766", primary, backup))
        assertFalse(SyncEndpointPolicy.isConfiguredEndpoint("http://192.168.1.200:8766", primary, backup))
        assertFalse(SyncEndpointPolicy.isConfiguredEndpoint("", primary, backup))
    }

    @Test
    fun classifyEndpointPathLabelsKnownTransports() {
        assertEquals("USB 反向代理", SyncEndpointPolicy.classifyEndpointPath("http://127.0.0.1:8766"))
        assertEquals("Tailscale", SyncEndpointPolicy.classifyEndpointPath("http://100.88.1.2:8766"))
        assertEquals("局域网 LAN", SyncEndpointPolicy.classifyEndpointPath("http://192.168.1.10:8766"))
        assertEquals("HTTPS", SyncEndpointPolicy.classifyEndpointPath("https://sync.example.com"))
        assertEquals("未连接", SyncEndpointPolicy.classifyEndpointPath(""))
    }
}
