import React from "react";
import { NavLink, Outlet, useNavigate } from "react-router-dom";
import { motion, AnimatePresence } from "framer-motion";
import { useAuthStore } from "../../store/authStore";
import { useThemeStore } from "../../store/themeStore";
import { getStoredPlayerProfileSummary } from "../../services/playerProfile";
import { resolveMediaUrl, notificationsApi } from "../../lib/api";
import { useToastStore } from "../../store/toastStore";
import ToastHost from "../ui/ToastHost";
import logoImage from '/logo.webp';


// Navigation items configuration
interface NavItem {
  to: string;
  icon: string;
  label: string;
}

function getSettingsPath(role?: string) {
  if (role === 'PLAYER') return '/player/settings';
  if (role === 'COACH') return '/coach/settings';
  return '/settings';
}

// Role-specific dashboard items
const dashboardItems: Record<string, NavItem[]> = {
  PLAYER: [
    { to: "/player", icon: "fas fa-home", label: "Dashboard" },
    { to: "/player/profile", icon: "fas fa-user-edit", label: "Profile" },
    { to: "/player/:id", icon: "fas fa-chart-bar", label: "My Performance" },
    { to: "/player/videos", icon: "fas fa-video", label: "My Videos" },
    { to: "/player/bowling", icon: "fas fa-bowling-ball", label: "Bowling" },
    { to: "/player/batting", icon: "fas fa-baseball-bat-ball", label: "Batting" },
    { to: "/player/submissions", icon: "fas fa-paper-plane", label: "Submissions" },
    { to: "/player/my-coaches", icon: "fas fa-chalkboard-teacher", label: "My Coaches" },
    { to: "/browse-content", icon: "fas fa-graduation-cap", label: "Learning Hub" },
    { to: "/matches", icon: "fas fa-calendar", label: "Matches" },
    { to: "/player/messages", icon: "fas fa-comments", label: "Messages" },
    { to: "/chat", icon: "fas fa-robot", label: "AI Chat" },
    { to: "/player/subscription", icon: "fas fa-star", label: "Subscription" },
    { to: "/library", icon: "fas fa-video", label: "Library" },
    { to: "/requests", icon: "fas fa-comment-dots", label: "Requests" },
    { to: "/notifications", icon: "fas fa-bell", label: "Notifications" },
    { to: getSettingsPath('PLAYER'), icon: "fas fa-cog", label: "Settings" },
  ],
  COACH: [
    { to: '/coach', icon: 'fas fa-home', label: 'Dashboard' },
    { to: '/coach/upload', icon: 'fas fa-cloud-upload-alt', label: 'Upload' },
    { to: '/coach/profile', icon: 'fas fa-user-circle', label: 'My Profile' },
    { to: '/coach/players', icon: 'fas fa-users', label: 'My Players' },
    { to: '/coach/submissions', icon: 'fas fa-inbox', label: 'Video Reviews' },
    { to: '/coach/sessions', icon: 'fas fa-calendar-alt', label: 'Sessions' },
    { to: '/coach/availability', icon: 'fas fa-clock', label: 'Availability' },
    { to: '/coach/training-plans', icon: 'fas fa-book-open', label: 'Training Plans' },
    { to: '/coach/analytics', icon: 'fas fa-chart-line', label: 'Analytics' },
    { to: '/coach/reviews', icon: 'fas fa-star', label: 'Reviews' },
    { to: '/coach/earnings', icon: 'fas fa-wallet', label: 'Earnings' },
    { to: '/coach/content', icon: 'fas fa-photo-video', label: 'My Content' },
    { to: '/coach/messages', icon: 'fas fa-comments', label: 'Messages' },
    { to: '/chat', icon: 'fas fa-robot', label: 'AI Chat' },
    { to: '/coach/subscription', icon: 'fas fa-crown', label: 'Subscription' },
    { to: '/library', icon: 'fas fa-video', label: 'Library' },
    { to: '/notifications', icon: 'fas fa-bell', label: 'Notifications' },
    { to: getSettingsPath('COACH'), icon: 'fas fa-cog', label: 'Settings' },
  ],
  ADMIN: [
    { to: "/admin", icon: "fas fa-home", label: "Dashboard" },
    { to: "/admin/upload", icon: "fas fa-cloud-upload-alt", label: "Upload" },
    { to: "/admin/users", icon: "fas fa-users", label: "User Management" },
    { to: "/admin/coaches", icon: "fas fa-user-check", label: "Coach Approvals" },
    { to: "/admin/plans", icon: "fas fa-tags", label: "Plans" },
    { to: "/library", icon: "fas fa-video", label: "Library" },
    { to: "/requests", icon: "fas fa-comment-dots", label: "Requests" },
    { to: getSettingsPath('ADMIN'), icon: "fas fa-cog", label: "Settings" },
  ],
};

interface DashboardLayoutProps {
  children?: React.ReactNode;
}

export const DashboardLayout: React.FC<DashboardLayoutProps> = ({ children }) => {
  const { user, logout } = useAuthStore();
  const { theme } = useThemeStore();
  const navigate = useNavigate();
  const [sidebarOpen, setSidebarOpen] = React.useState(false);
  const [playerProfile, setPlayerProfile] = React.useState(() => getStoredPlayerProfileSummary());

  // Notification polling — seed on first fetch, toast on new arrivals
  const seenNotifIds = React.useRef<Set<string>>(new Set());
  const notifInitialized = React.useRef(false);

  React.useEffect(() => {
    if (!user?.id || !localStorage.getItem('access_token')) return;
    seenNotifIds.current.clear();
    notifInitialized.current = false;

    const poll = async () => {
      try {
        const { data } = await notificationsApi.getAll();
        if (!notifInitialized.current) {
          data.notifications.forEach((n: { id: string }) => seenNotifIds.current.add(n.id));
          notifInitialized.current = true;
          return;
        }
        data.notifications
          .filter((n: { id: string }) => !seenNotifIds.current.has(n.id))
          .forEach((n: { id: string; title: string; type: string }) => {
            seenNotifIds.current.add(n.id);
            const variant = ['submission', 'review', 'report'].includes(n.type) ? 'success' : 'info';
            useToastStore.getState().pushToast(n.title, variant, 5000);
          });
      } catch { /* ignore polling errors */ }
    };

    poll();
    const intervalId = setInterval(poll, 30_000);
    return () => clearInterval(intervalId);
  }, [user?.id]);

  React.useEffect(() => {
    const refresh = () => setPlayerProfile(getStoredPlayerProfileSummary());
    refresh();

    window.addEventListener("pitchvision:playerProfileUpdated", refresh);
    window.addEventListener("storage", refresh);
    return () => {
      window.removeEventListener("pitchvision:playerProfileUpdated", refresh);
      window.removeEventListener("storage", refresh);
    };
  }, [user]);
  
  const sidebarName = playerProfile.fullName || user?.name || user?.email || "User";
  const sidebarAvatar = resolveMediaUrl(user?.profile_image_url || playerProfile.avatar || "");

  React.useEffect(() => {
    document.body.className = theme === 'light' ? 'light-theme' : '';
  }, [theme]);

  const handleLogout = () => {
    logout();
    navigate("/login");
  };

  const navItems = dashboardItems[user?.role || 'PLAYER'] || dashboardItems.PLAYER;


  const getRoleBadge = () => {
    switch (user?.role) {
      case "ADMIN":
        return (
          <span className="flex items-center gap-1 px-2 py-1 bg-gradient-to-r from-red-500/20 to-orange-500/20 text-red-400 text-xs rounded-full border border-red-500/30">
            <i className="fas fa-shield-alt text-[10px]"></i>
            Admin
          </span>
        );
      case "COACH":
        return (
          <span className="flex items-center gap-1 px-2 py-1 bg-gradient-to-r from-green-500/20 to-emerald-500/20 text-green-400 text-xs rounded-full border border-green-500/30">
            <i className="fas fa-chalkboard-teacher text-[10px]"></i>
            Coach
          </span>
        );
      default:
        return (
          <span className="flex items-center gap-1 px-2 py-1 bg-gradient-to-r from-blue-500/20 to-cyan-500/20 text-blue-400 text-xs rounded-full border border-blue-500/30">
            <i className="fas fa-running text-[10px]"></i>
            Player
          </span>
        );
    }
  };

  return (
    <div className={`min-h-screen relative overflow-hidden ${theme === 'dark'
        ? 'app-shell text-white'
        : 'app-shell-light text-slate-800'
      }`}>
      <ToastHost />
      {/* Background decorations */}
      <div className="fixed inset-0 overflow-hidden pointer-events-none">
        <motion.div
          animate={{ rotate: 360 }}
          transition={{ duration: 60, repeat: Infinity, ease: "linear" }}
          className="absolute top-20 right-20 w-64 h-64 bg-gradient-to-r from-blue-500/5 to-purple-500/5 rounded-full blur-3xl"
        />
        <motion.div
          animate={{ rotate: -360 }}
          transition={{ duration: 50, repeat: Infinity, ease: "linear" }}
          className="absolute bottom-20 left-20 w-80 h-80 bg-gradient-to-r from-purple-500/5 to-pink-500/5 rounded-full blur-3xl"
        />
      </div>

      {/* Mobile Header */}
      <header className={`lg:hidden fixed top-0 left-0 right-0 z-50 border-b ${theme === 'dark' ? 'glass border-white/10' : 'bg-white/80 backdrop-blur-xl border-slate-200/60 shadow-sm'}`}>
        <div className="flex items-center justify-between p-4">
          <div className="flex items-center gap-3">
            <img src={logoImage} alt="PitchVision" className="w-14 h-14 rounded-xl object-contain" />
            <span className={`font-bold text-xl ${theme === 'dark' ? 'text-white' : 'text-slate-800'}`}>PitchVision</span>
          </div>
          <motion.button
            whileTap={{ scale: 0.95 }}
            onClick={() => setSidebarOpen(!sidebarOpen)}
            className={`w-10 h-10 rounded-xl border flex items-center justify-center transition-all ${theme === 'dark' ? 'glass border-white/20 text-white hover:bg-white/10' : 'bg-slate-100 border-slate-200 text-slate-700 hover:bg-slate-200'}`}
          >
            <i className={`fas ${sidebarOpen ? 'fa-times' : 'fa-bars'}`}></i>
          </motion.button>
        </div>
      </header>

      {/* Desktop Sidebar - Always Visible */}
      <aside className={`hidden lg:block fixed top-0 left-0 z-40 h-screen w-72 border-r ${theme === 'dark'
          ? 'glass border-white/10'
          : 'bg-white/70 backdrop-blur-xl border-slate-200/60 shadow-lg'
        }`}>
        <div className="h-full flex flex-col">
          {/* Logo */}
          <div className={`flex items-center gap-3 p-6 border-b ${theme === 'dark' ? 'border-white/10' : 'border-slate-200/60'}`}>
            <img src={logoImage} alt="PitchVision" className="w-14 h-14 rounded-xl object-contain" />
            <div>
              <span className={`font-bold text-lg ${theme === 'dark' ? 'text-white' : 'text-slate-800'}`}>PitchVision</span>
              <p className={`text-xs ${theme === 'dark' ? 'text-white/50' : 'text-slate-400'}`}>AI Analytics</p>
            </div>
          </div>

          {/* User Info */}
          <div className={`p-4 border-b ${theme === 'dark' ? 'border-white/10' : 'border-slate-200/60'}`}>
            <motion.div
              whileHover={{ scale: 1.02 }}
              className={`rounded-2xl p-4 border cursor-pointer ${theme === 'dark'
                  ? 'glass border-white/10'
                  : 'bg-slate-50/80 border-slate-200/60'
                }`}
            >
              <div className="flex items-center gap-3">
                <div className="w-12 h-12 rounded-xl flex-shrink-0 overflow-hidden bg-gradient-to-r from-blue-400 to-purple-500 flex items-center justify-center text-white font-bold text-lg">
                  {sidebarAvatar
                    ? <img src={sidebarAvatar} alt={sidebarName} className="w-full h-full object-cover" onError={e => { e.currentTarget.style.display = 'none'; }}/>
                    : sidebarName.charAt(0).toUpperCase() || 'U'
                  }
                </div>
                <div className="flex-1 min-w-0">
                  <p className={`text-sm font-medium truncate ${theme === 'dark' ? 'text-white' : 'text-slate-800'}`}>
                    {sidebarName}
                  </p>
                  <p className={`text-xs truncate ${theme === 'dark' ? 'text-white/45' : 'text-slate-400'}`}>
                    {user?.email || "No email available"}
                  </p>
                  <div className="mt-1">
                    {getRoleBadge()}
                  </div>
                </div>
              </div>
            </motion.div>
          </div>

          {/* Navigation */}
          <nav className="flex-1 p-4 space-y-2 overflow-y-auto">
            {navItems.map((item, index) => {
              const target = item.to.includes(':id') ? item.to.replace(':id', user?.id || '') : item.to;
              return (
              <motion.div
                key={target}
                initial={{ opacity: 0, x: -20 }}
                animate={{ opacity: 1, x: 0 }}
                transition={{ delay: index * 0.1 }}
              >
                <NavLink
                  to={target}
                  end={item.label === "Dashboard"}
                  onClick={() => setSidebarOpen(false)}
                  className={({ isActive }) =>
                    `flex items-center gap-3 px-4 py-3 rounded-xl transition-all duration-300 group border ${theme === 'dark'
                      ? isActive
                        ? "bg-gradient-to-r from-blue-500/20 to-purple-500/20 text-white border-white/20"
                        : "text-white/60 hover:text-white hover:bg-white/5 border-transparent"
                      : isActive
                        ? "bg-gradient-to-r from-blue-500/10 to-purple-500/10 text-blue-600 border-blue-200"
                        : "text-slate-600 hover:text-slate-900 hover:bg-slate-100/70 border-transparent"
                    }`
                  }
                >
                  {({ isActive }) => (
                    <>
                      <div className={`w-9 h-9 rounded-lg flex items-center justify-center transition-all duration-300 ${theme === 'dark'
                          ? isActive
                            ? 'bg-gradient-to-r from-blue-500 to-purple-600'
                            : 'bg-white/10 group-hover:bg-white/20'
                          : isActive
                            ? 'bg-gradient-to-r from-blue-500 to-purple-600'
                            : 'bg-slate-200/70 group-hover:bg-slate-300/70'
                        }`}>
                        <i className={`${item.icon} text-sm ${isActive ? 'text-white' : theme === 'dark' ? 'text-white/60 group-hover:text-white' : 'text-slate-500 group-hover:text-slate-800'
                          }`}></i>
                      </div>
                      <span className="font-medium">{item.label}</span>
                      {isActive && (
                        <motion.div
                          layoutId="activeIndicator"
                          className="ml-auto w-2 h-2 rounded-full bg-gradient-to-r from-blue-400 to-purple-500"
                        />
                      )}
                    </>
                  )}
                </NavLink>
              </motion.div>
              );
            })}
          </nav>

          {/* Logout */}
          <div className={`p-4 border-t ${theme === 'dark' ? 'border-white/10' : 'border-slate-200/60'}`}>
            <motion.button
              whileHover={{ scale: 1.02 }}
              whileTap={{ scale: 0.98 }}
              onClick={handleLogout}
              className={`w-full flex items-center gap-3 px-4 py-3 rounded-xl transition-all duration-300 group ${theme === 'dark'
                  ? 'text-white/60 hover:text-red-400 hover:bg-red-500/10'
                  : 'text-slate-600 hover:text-red-600 hover:bg-red-50/70'
                }`}
            >
              <div className={`w-9 h-9 rounded-lg flex items-center justify-center transition-all duration-300 ${theme === 'dark'
                  ? 'bg-white/10 group-hover:bg-red-500/20'
                  : 'bg-slate-200/70 group-hover:bg-red-100/70'
                }`}>
                <i className="fas fa-sign-out-alt text-sm"></i>
              </div>
              <span className="font-medium">Log out</span>
            </motion.button>
          </div>
        </div>
      </aside>

      {/* Mobile Sidebar */}
      <AnimatePresence>
        {sidebarOpen && (
          <>
            {/* Overlay */}
            <motion.div
              initial={{ opacity: 0 }}
              animate={{ opacity: 1 }}
              exit={{ opacity: 0 }}
              onClick={() => setSidebarOpen(false)}
              className="fixed inset-0 z-30 bg-black/60 backdrop-blur-sm lg:hidden"
            />

            {/* Mobile Sidebar */}
            <motion.aside
              initial={{ x: -288 }}
              animate={{ x: 0 }}
              exit={{ x: -288 }}
              transition={{ type: "spring", damping: 25, stiffness: 200 }}
              className={`fixed top-0 left-0 z-40 h-screen w-72 border-r lg:hidden ${theme === 'dark' ? 'glass border-white/10' : 'bg-white/90 backdrop-blur-xl border-slate-200/60 shadow-xl'}`}
            >
              <div className="h-full flex flex-col">
                {/* Mobile Logo */}
                <div className={`flex items-center gap-3 p-6 border-b ${theme === 'dark' ? 'border-white/10' : 'border-slate-200/60'}`}>
                  <img src={logoImage} alt="PitchVision" className="w-14 h-14 rounded-xl object-contain" />
                  <div>
                    <span className={`font-bold text-lg ${theme === 'dark' ? 'text-white' : 'text-slate-800'}`}>PitchVision</span>
                    <p className={`text-xs ${theme === 'dark' ? 'text-white/50' : 'text-slate-400'}`}>AI Analytics</p>
                  </div>
                </div>

                {/* User Info */}
                <div className={`p-4 border-b ${theme === 'dark' ? 'border-white/10' : 'border-slate-200/60'}`}>
                  <div className={`rounded-2xl p-4 border ${theme === 'dark' ? 'glass border-white/10' : 'bg-slate-50/80 border-slate-200/60'}`}>
                    <div className="flex items-center gap-3">
                      <div className="w-12 h-12 rounded-xl flex-shrink-0 overflow-hidden bg-gradient-to-r from-blue-400 to-purple-500 flex items-center justify-center text-white font-bold text-lg">
                        {sidebarAvatar
                          ? <img src={sidebarAvatar} alt={sidebarName} className="w-full h-full object-cover" onError={e => { e.currentTarget.style.display = 'none'; }}/>
                          : sidebarName.charAt(0).toUpperCase() || 'U'
                        }
                      </div>
                      <div className="flex-1 min-w-0">
                        <p className={`text-sm font-medium truncate ${theme === 'dark' ? 'text-white' : 'text-slate-800'}`}>
                          {sidebarName}
                        </p>
                        <p className={`text-xs truncate ${theme === 'dark' ? 'text-white/45' : 'text-slate-400'}`}>
                          {user?.email || "No email available"}
                        </p>
                        <div className="mt-1">
                          {getRoleBadge()}
                        </div>
                      </div>
                    </div>
                  </div>
                </div>

                {/* Navigation */}
                <nav className="flex-1 p-4 space-y-2 overflow-y-auto">
                  {navItems.map((item) => (
                    <NavLink
                      key={item.to}
                      to={item.to}
                      end={item.label === "Dashboard"}
                      onClick={() => setSidebarOpen(false)}
                      className={({ isActive }) =>
                        `flex items-center gap-3 px-4 py-3 rounded-xl transition-all duration-300 border ${theme === 'dark'
                          ? isActive
                            ? 'bg-gradient-to-r from-blue-500/20 to-purple-500/20 text-white border-white/20'
                            : 'text-white/60 hover:text-white hover:bg-white/5 border-transparent'
                          : isActive
                            ? 'bg-gradient-to-r from-blue-500/10 to-purple-500/10 text-blue-600 border-blue-200'
                            : 'text-slate-600 hover:text-slate-900 hover:bg-slate-100/70 border-transparent'
                        }`
                      }
                    >
                      {({ isActive }) => (
                        <>
                          <div className={`w-9 h-9 rounded-lg flex items-center justify-center ${
                            theme === 'dark'
                              ? isActive ? 'bg-gradient-to-r from-blue-500 to-purple-600' : 'bg-white/10'
                              : isActive ? 'bg-gradient-to-r from-blue-500 to-purple-600' : 'bg-slate-200/70'
                          }`}>
                            <i className={`${item.icon} text-sm ${isActive ? 'text-white' : theme === 'dark' ? 'text-white/60' : 'text-slate-500'}`}></i>
                          </div>
                          <span className="font-medium">{item.label}</span>
                        </>
                      )}
                    </NavLink>
                  ))}
                </nav>

                {/* Logout */}
                <div className={`p-4 border-t ${theme === 'dark' ? 'border-white/10' : 'border-slate-200/60'}`}>
                  <button
                    onClick={handleLogout}
                    className={`w-full flex items-center gap-3 px-4 py-3 rounded-xl transition-all duration-300 ${theme === 'dark' ? 'text-white/60 hover:text-red-400 hover:bg-red-500/10' : 'text-slate-600 hover:text-red-600 hover:bg-red-50/70'}`}
                  >
                    <div className={`w-9 h-9 rounded-lg flex items-center justify-center ${theme === 'dark' ? 'bg-white/10' : 'bg-slate-200/70'}`}>
                      <i className="fas fa-sign-out-alt text-sm"></i>
                    </div>
                    <span className="font-medium">Log out</span>
                  </button>
                </div>
              </div>
            </motion.aside>
          </>
        )}
      </AnimatePresence>

      {/* Main Content */}
      <main className="lg:ml-72 pt-16 lg:pt-0 min-h-screen relative">
        <div className="p-6 lg:p-8 max-w-7xl mx-auto">
          {children || <Outlet />}
        </div>
      </main>
    </div>
  );
};

export default DashboardLayout;
