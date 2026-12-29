@preconcurrency import AuthenticationServices
import Foundation
import UIKit

/// Native Sign in with Apple coordinator bridged via `BridgeChannel.auth = "mwAuth"`.
///
/// Produces exact payloads expected by FastAPI `POST /v1/auth/apple` and `POST /v1/auth/reauth/apple`:
/// `{ identityToken, authorizationCode, displayEmail, userIdentifier }`.
/// Strictly Swift 6.0 `complete` concurrency & iOS 16.0+ compatible (zero `UIScreen.main` / deprecated `keyWindow`).
@MainActor
final class NativeAuthCoordinator: NSObject,
    @preconcurrency ASAuthorizationControllerDelegate,
    @preconcurrency ASAuthorizationControllerPresentationContextProviding {

    private weak var biometricLock: BiometricLockManager?
    private let emitEvent: @MainActor ([String: Any]) -> Void
    private var activeReqId: String?
    private var activeController: ASAuthorizationController?
    private var activeTimeoutTask: Task<Void, Never>?

    init(
        biometricLock: BiometricLockManager?,
        emitEvent: @escaping @MainActor ([String: Any]) -> Void
    ) {
        self.biometricLock = biometricLock
        self.emitEvent = emitEvent
        super.init()
    }

    func teardown() {
        activeTimeoutTask?.cancel()
        activeTimeoutTask = nil
        if let reqId = activeReqId {
            activeReqId = nil
            emitEvent([
                "type": "auth.appleResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": true,
                "error": "coordinator_teardown",
            ])
        }
        activeController = nil
    }

    func handleBridgeMessage(_ body: Any) {
        guard let dict = body as? [String: Any] else { return }
        let reqId = (dict["reqId"] as? String) ?? ""
        let action = ((dict["action"] as? String) ?? "signIn")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()

        switch action {
        case "capabilities", "isavailable", "status":
            emitEvent([
                "type": "auth.appleResult",
                "reqId": reqId,
                "ok": true,
                "available": true,
                "provider": "apple",
            ])
        case "signin", "signinwithapple", "apple", "login", "reauth", "reauthwithapple":
            startAppleSignIn(
                reqId: reqId,
                isReauth: (action == "reauth" || action == "reauthwithapple"),
                nonce: dict["nonce"] as? String,
                requestFullName: (dict["requestFullName"] as? Bool) ?? false
            )
        default:
            emitEvent([
                "type": "auth.appleResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": false,
                "error": "unsupported_action",
            ])
        }
    }

    private func startAppleSignIn(
        reqId: String,
        isReauth: Bool,
        nonce: String?,
        requestFullName: Bool
    ) {
        guard activeReqId == nil else {
            emitEvent([
                "type": "auth.appleResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": true,
                "error": "auth_in_progress",
            ])
            return
        }

        let provider = ASAuthorizationAppleIDProvider()
        let request = provider.createRequest()
        if isReauth {
            request.requestedScopes = []
        } else {
            var scopes: [ASAuthorization.Scope] = [.email]
            if requestFullName {
                scopes.append(.fullName)
            }
            request.requestedScopes = scopes
        }
        if let nonce = nonce?.trimmingCharacters(in: .whitespacesAndNewlines), !nonce.isEmpty {
            request.nonce = nonce
        }

        let controller = ASAuthorizationController(authorizationRequests: [request])
        controller.delegate = self
        controller.presentationContextProvider = self

        activeReqId = reqId
        activeController = controller
        armWatchdog(reqId: reqId, timeoutSeconds: 120.0)
        biometricLock?.suppressNextInactiveLock(forSeconds: 2.5)
        controller.performRequests()
    }

    private func armWatchdog(reqId: String, timeoutSeconds: Double) {
        activeTimeoutTask?.cancel()
        let ns = UInt64(max(5.0, timeoutSeconds) * 1_000_000_000.0)
        activeTimeoutTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: ns)
            guard let self, !Task.isCancelled, self.activeReqId == reqId else { return }
            self.activeReqId = nil
            self.activeController = nil
            self.activeTimeoutTask = nil
            self.emitEvent([
                "type": "auth.appleResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": true,
                "error": "timeout",
            ])
        }
    }

    private func settle(payload: [String: Any]) {
        activeTimeoutTask?.cancel()
        activeTimeoutTask = nil
        activeReqId = nil
        activeController = nil
        emitEvent(payload)
    }

    /// Pure Sendable payload builder verified by `MindWeaveTests`.
    nonisolated static func buildAppleAuthResultPayload(
        reqId: String,
        identityTokenData: Data?,
        authorizationCodeData: Data?,
        email: String?,
        userIdentifier: String
    ) -> [String: Any] {
        guard let tokenData = identityTokenData,
              let identityToken = String(data: tokenData, encoding: .utf8),
              !identityToken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return [
                "type": "auth.appleResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": false,
                "error": "missing_identity_token",
            ]
        }

        var payload: [String: Any] = [
            "type": "auth.appleResult",
            "reqId": reqId,
            "ok": true,
            "cancelled": false,
            "provider": "apple",
            "identityToken": identityToken,
            "userIdentifier": userIdentifier,
        ]
        if let codeData = authorizationCodeData,
           let authCode = String(data: codeData, encoding: .utf8),
           !authCode.isEmpty {
            payload["authorizationCode"] = authCode
        }
        if let email = email?.trimmingCharacters(in: .whitespacesAndNewlines), !email.isEmpty {
            payload["displayEmail"] = email
        }
        return payload
    }

    // MARK: - ASAuthorizationControllerPresentationContextProviding

    func presentationAnchor(for controller: ASAuthorizationController) -> ASPresentationAnchor {
        let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
        if let activeScene = scenes.first(where: { $0.activationState == .foregroundActive }),
           let window = activeScene.windows.first(where: { $0.isKeyWindow }) ?? activeScene.windows.first {
            return window
        }
        if let fallbackScene = scenes.first,
           let window = fallbackScene.windows.first {
            return window
        }
        return ASPresentationAnchor()
    }

    // MARK: - ASAuthorizationControllerDelegate

    func authorizationController(
        controller: ASAuthorizationController,
        didCompleteWithAuthorization authorization: ASAuthorization
    ) {
        let reqId = activeReqId ?? ""
        guard let credential = authorization.credential as? ASAuthorizationAppleIDCredential else {
            settle(payload: [
                "type": "auth.appleResult",
                "reqId": reqId,
                "ok": false,
                "cancelled": false,
                "error": "unsupported_credential",
            ])
            return
        }

        let payload = Self.buildAppleAuthResultPayload(
            reqId: reqId,
            identityTokenData: credential.identityToken,
            authorizationCodeData: credential.authorizationCode,
            email: credential.email,
            userIdentifier: credential.user
        )
        settle(payload: payload)
    }

    func authorizationController(
        controller: ASAuthorizationController,
        didCompleteWithError error: any Error
    ) {
        let reqId = activeReqId ?? ""
        let isCanceled: Bool
        if let authError = error as? ASAuthorizationError {
            isCanceled = (authError.code == .canceled)
        } else {
            isCanceled = false
        }
        settle(payload: [
            "type": "auth.appleResult",
            "reqId": reqId,
            "ok": false,
            "cancelled": isCanceled,
            "error": isCanceled ? "cancelled" : error.localizedDescription,
        ])
    }
}
