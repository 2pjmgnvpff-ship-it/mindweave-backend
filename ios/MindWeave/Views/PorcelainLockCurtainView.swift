import SwiftUI

/// Luminous Gleb Morning-Light privacy curtain shielding MindWeave's private journals
/// during App Switcher snapshots (`.inactive`) and Face ID / Touch ID / Passcode lock (`.locked`).
///
/// Hardening invariants (`MW-044`):
/// - Zero entrance animation (`animation(nil)` + disabled transition transaction) so iOS App Switcher
///   never snapshots unblurred or half-faded journal content.
/// - Strict VoiceOver modal containment (`.accessibilityAddTraits(.isModal)`) blocking underlying WebView.
/// - Graceful passcode-unavailable recovery controls preventing permanent lockout if device passcode is removed.
@MainActor
struct PorcelainLockCurtainView: View {
    @ObservedObject var lockManager: BiometricLockManager

    private static let porcelainBg = Color(red: 0.980, green: 0.965, blue: 0.941) // #FAF6F0
    private static let peachGlow = Color(red: 1.0, green: 0.776, blue: 0.604).opacity(0.55)
    private static let goldGlow = Color(red: 0.988, green: 0.894, blue: 0.729).opacity(0.45)
    private static let warmInk = Color(red: 0.145, green: 0.122, blue: 0.106)     // #251F1B
    private static let mutedInk = Color(red: 0.435, green: 0.392, blue: 0.357)    // #6F645B
    private static let accentStart = Color(red: 0.302, green: 0.231, blue: 0.196)
    private static let accentEnd = Color(red: 0.204, green: 0.153, blue: 0.129)

    var body: some View {
        let shouldCover = lockManager.shouldCoverContent
        ZStack {
            Self.porcelainBg
                .ignoresSafeArea()
                .accessibilityHidden(true)

            RadialGradient(
                colors: [Self.peachGlow, .clear],
                center: UnitPoint(x: 0.92, y: 0.08),
                startRadius: 12,
                endRadius: 340
            )
            .ignoresSafeArea()
            .accessibilityHidden(true)

            RadialGradient(
                colors: [Self.goldGlow, .clear],
                center: UnitPoint(x: 0.10, y: 0.88),
                startRadius: 12,
                endRadius: 280
            )
            .ignoresSafeArea()
            .accessibilityHidden(true)

            VStack(spacing: 20) {
                Spacer()

                ZStack {
                    Circle()
                        .fill(
                            RadialGradient(
                                colors: [.white, Color(red: 0.984, green: 0.875, blue: 0.776)],
                                center: UnitPoint(x: 0.34, y: 0.28),
                                startRadius: 4,
                                endRadius: 48
                            )
                        )
                        .frame(width: 82, height: 82)
                        .overlay(
                            Circle()
                                .stroke(Color.white.opacity(0.95), lineWidth: 2)
                        )
                        .shadow(color: Color(red: 0.85, green: 0.56, blue: 0.36).opacity(0.28), radius: 22, x: 0, y: 10)

                    Text("心络")
                        .font(.system(size: 22, weight: .semibold, design: .serif))
                        .foregroundStyle(Self.warmInk)
                }
                .accessibilityHidden(true)

                VStack(spacing: 6) {
                    Text(lockManager.isLocked ? "心络已为你收好" : "心络")
                        .font(.system(size: 20, weight: .semibold, design: .serif))
                        .foregroundStyle(Self.warmInk)
                        .accessibilityAddTraits(.isHeader)

                    if lockManager.isLocked {
                        Text(lockManager.isPasscodeUnavailable
                             ? "当前设备未开启系统密码或生物识别"
                             : "你的手帐仅限本人翻阅")
                            .font(.system(size: 13.5))
                            .foregroundStyle(Self.mutedInk)
                    }
                }

                if lockManager.isLocked {
                    if lockManager.isPasscodeUnavailable {
                        VStack(spacing: 12) {
                            Button {
                                lockManager.recoverFromUnavailablePasscode()
                            } label: {
                                HStack(spacing: 8) {
                                    Image(systemName: "person.badge.key.fill")
                                        .font(.system(size: 15, weight: .medium))
                                    Text("验证心络账号并解除锁屏")
                                        .font(.system(size: 15, weight: .semibold))
                                }
                                .foregroundStyle(Color(red: 1.0, green: 0.984, blue: 0.969))
                                .padding(.horizontal, 24)
                                .padding(.vertical, 13)
                                .background(
                                    LinearGradient(colors: [Self.accentStart, Self.accentEnd], startPoint: .topLeading, endPoint: .bottomTrailing)
                                )
                                .clipShape(Capsule())
                                .shadow(color: Self.accentEnd.opacity(0.24), radius: 14, x: 0, y: 6)
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("使用心络账号重新验证并关闭应用锁")
                            .accessibilityHint("轻点后将自动关闭设备应用锁，并引导你重新验证心络账号")
                            .accessibilityIdentifier("mindweave.lockCurtain.recoverFallback")

                            Button {
                                lockManager.openSystemSettings()
                            } label: {
                                HStack(spacing: 6) {
                                    Image(systemName: "gearshape.fill")
                                        .font(.system(size: 13.5, weight: .medium))
                                    Text("前往系统设置开启密码")
                                        .font(.system(size: 13.5, weight: .medium))
                                }
                                .foregroundStyle(Self.warmInk)
                                .padding(.horizontal, 18)
                                .padding(.vertical, 9)
                                .background(Color.white.opacity(0.76))
                                .clipShape(Capsule())
                                .overlay(
                                    Capsule().stroke(Self.warmInk.opacity(0.14), lineWidth: 1)
                                )
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel("前往系统设置开启设备密码")
                            .accessibilityIdentifier("mindweave.lockCurtain.openSettings")
                        }
                        .padding(.top, 8)
                    } else {
                        Button {
                            lockManager.triggerUnlock(userInitiated: true)
                        } label: {
                            HStack(spacing: 8) {
                                Image(systemName: iconName(for: lockManager.cachedBiometryKind))
                                    .font(.system(size: 15, weight: .medium))
                                Text(unlockButtonLabel)
                                    .font(.system(size: 15, weight: .semibold))
                            }
                            .foregroundStyle(Color(red: 1.0, green: 0.984, blue: 0.969))
                            .padding(.horizontal, 26)
                            .padding(.vertical, 13)
                            .background(
                                LinearGradient(colors: [Self.accentStart, Self.accentEnd], startPoint: .topLeading, endPoint: .bottomTrailing)
                            )
                            .clipShape(Capsule())
                            .shadow(color: Self.accentEnd.opacity(0.24), radius: 14, x: 0, y: 6)
                        }
                        .buttonStyle(.plain)
                        .disabled(lockManager.isAuthenticating)
                        .padding(.top, 8)
                        .accessibilityLabel(unlockButtonLabel)
                        .accessibilityHint("使用系统生物识别或设备密码解锁心络手帐")
                        .accessibilityIdentifier("mindweave.lockCurtain.unlockButton")

                        Text("轻点解锁，或使用设备密码")
                            .font(.system(size: 12))
                            .foregroundStyle(Self.mutedInk)
                    }

                    if let err = lockManager.lastErrorMessage, !err.isEmpty {
                        Text(err)
                            .font(.system(size: 12))
                            .foregroundStyle(Self.mutedInk)
                            .multilineTextAlignment(.center)
                            .padding(.horizontal, 36)
                            .padding(.top, 2)
                            .accessibilityLabel("锁屏提示：\(err)")
                    }
                }

                Spacer()
            }
            .padding(.horizontal, 24)
        }
        .contentShape(Rectangle())
        .animation(nil, value: shouldCover)
        .transaction { tx in
            if shouldCover {
                tx.animation = nil
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityAddTraits(.isModal)
        .accessibilityIdentifier("mindweave.lockCurtain")
        .onTapGesture {
            if lockManager.isLocked && !lockManager.isAuthenticating && !lockManager.isPasscodeUnavailable {
                lockManager.triggerUnlock(userInitiated: true)
            }
        }
    }

    private var unlockButtonLabel: String {
        switch lockManager.cachedBiometryKind {
        case "faceID", "touchID", "opticID":
            return "\(lockManager.cachedBiometryLabelCn) 解锁"
        default:
            return "解锁手帐"
        }
    }

    private func iconName(for kind: String) -> String {
        switch kind {
        case "faceID": return "faceid"
        case "touchID": return "touchid"
        case "opticID": return "opticid"
        default: return "lock.fill"
        }
    }
}
