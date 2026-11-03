package com.ureka.chat

import org.springframework.web.bind.annotation.GetMapping
import org.springframework.web.bind.annotation.RestController

@RestController
class BootstrapController {
    @GetMapping("/internal/bootstrap")
    fun bootstrap(): Map<String, String> = mapOf(
        "service" to "ureka-chat",
        "status" to "bootstrap",
        "businessFeatures" to "not-implemented"
    )
}
