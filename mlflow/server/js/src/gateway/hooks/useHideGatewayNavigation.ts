import { isEmbeddedMode } from '../../common/utils/embeddedMode';
import { SERVER_FEATURE_KEYS, useFeatureEnabled } from '../../experiment-tracking/hooks/useServerInfo';

/** True when the gateway UI runs gateway-only or embedded, where navigation and breadcrumbs are hidden. */
export const useHideGatewayNavigation = (): boolean => {
  const gatewayOnly = useFeatureEnabled(SERVER_FEATURE_KEYS.GATEWAY_ONLY, false);
  return gatewayOnly || isEmbeddedMode();
};
