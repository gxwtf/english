'use client';

import { useState, useEffect } from 'react';
import { Settings, Tag as TagIcon, Shield, Sparkles, Layers, SunMoon, BookOpenCheck } from 'lucide-react';
import { useAuth } from '@/hooks/useAuth';
import { UnauthenticatedPage } from '@/components/UnauthenticatedPage';
import { Navbar } from '@/components/Navbar';
import { TagEditModal } from '@/components/TagEditModal';
import { AiSettingsModal } from '@/components/AiSettingsModal';
import { StudyQueueSettingsDialog } from '@/components/StudyQueueSettingsDialog';
import { ReviewScopeModal } from '@/components/ReviewScopeModal';
import { AdminWordbooksPage } from '@/components/AdminWordbooksPage';
import { ThemeSettingsDialog } from '@/components/theme/theme-settings-dialog';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { loadTagConfigs, saveTagConfigs } from '@/actions/words';
import type { WordTag, TagConfig } from '@/types/word';

export function SettingsPageContent() {
  const { isLoggedIn, isClient, isLoading, userInfo } = useAuth();
  const isAdmin = !!userInfo && Number(userInfo.admin) > 0;
  const [allTagConfigs, setAllTagConfigs] = useState<Record<WordTag, TagConfig>>({});
  const [showTagEditModal, setShowTagEditModal] = useState(false);
  const [showAiSettings, setShowAiSettings] = useState(false);
  const [showReviewScope, setShowReviewScope] = useState(false);
  const [showStudyQueueSettings, setShowStudyQueueSettings] = useState(false);
  const [showSystemWordbooks, setShowSystemWordbooks] = useState(false);
  const [showThemeSettings, setShowThemeSettings] = useState(false);
  const [loading, setLoading] = useState(true);

  // 加载标签配置
  const loadTags = async () => {
    try {
      const loadedTagConfigs = await loadTagConfigs();
      setAllTagConfigs(loadedTagConfigs);
    } catch (error) {
      console.error('加载标签配置失败:', error);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadTags();
  }, []);

  // 处理标签配置更新
  const handleTagsUpdate = async (newTagConfigs: Record<WordTag, TagConfig>) => {
    try {
      await saveTagConfigs(newTagConfigs);
      setAllTagConfigs(newTagConfigs);
    } catch (error) {
      console.error('更新标签配置失败:', error);
    }
  };

  // 加载中状态
  if (!isClient || isLoading || loading) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-gray-50 to-gray-100 dark:from-background dark:to-card">
        <div className="text-center">
          <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-muted-foreground mx-auto"></div>
          <p className="mt-4 text-muted-foreground">加载中...</p>
        </div>
      </div>
    );
  }

  // 未登录状态
  if (!isLoggedIn) {
    return <UnauthenticatedPage />;
  }

  const menuItems = [
    {
      id: 'appearance',
      icon: SunMoon,
      title: '外观',
      description: '浅色 / 深色 / 跟随系统，选择界面配色',
      onClick: () => setShowThemeSettings(true),
    },
    {
      id: 'ai',
      icon: Sparkles,
      title: 'AI 出题设置',
      description: '配置 AI 出题与批改使用的大模型，可使用系统模型或自定义 API',
      onClick: () => setShowAiSettings(true),
    },
    {
      id: 'review-scope',
      icon: Layers,
      title: '一键复习范围设置',
      description: '选择首页「一键复习」使用的单词范围（全部或指定单词本）',
      onClick: () => setShowReviewScope(true),
    },
    {
      id: 'study-queue',
      icon: BookOpenCheck,
      title: '背单词设置',
      description: '调整每批词的范围和每个词要答对几次',
      onClick: () => setShowStudyQueueSettings(true),
    },
    {
      id: 'tags',
      icon: TagIcon,
      title: '标签管理',
      description: '创建、编辑和组织标签，用于单词本中的单词分类',
      onClick: () => setShowTagEditModal(true),
    },
    ...(isAdmin
      ? [
          {
            id: 'system-wordbooks',
            icon: Shield,
            title: '系统单词本管理',
            description: '上传和管理系统单词本，供所有用户新建单词本时导入',
            onClick: () => setShowSystemWordbooks(true),
          },
        ]
      : []),
  ];

  return (
    <div className="min-h-screen bg-gray-50 dark:bg-background">
      <Navbar currentPage="settings" />

      <div className="max-w-4xl mx-auto px-4 sm:px-6 lg:px-8 py-4 sm:py-6 lg:py-8">
        {/* 标题栏 */}
        <div className="mb-6 sm:mb-8">
          <div className="flex items-center gap-3 mb-2">
            <Settings className="h-6 w-6 text-gray-700 dark:text-gray-300" />
            <h1 className="text-2xl sm:text-3xl font-bold text-gray-900 dark:text-white">
              设置
            </h1>
          </div>
          <p className="text-sm sm:text-base text-muted-foreground">
            管理您的应用设置和偏好
          </p>
        </div>

        {/* 设置菜单列表 */}
        <div className="space-y-3">
          {menuItems.map((item) => {
            const IconComponent = item.icon;
            return (
              <button
                key={item.id}
                onClick={item.onClick}
                className="w-full bg-card rounded-lg shadow-sm border border-gray-200 dark:border-border p-4 sm:p-6 text-left hover:shadow-md transition-all duration-200 group"
              >
                <div className="flex items-center gap-4">
                  <div className="w-12 h-12 bg-gradient-to-br from-blue-100 to-indigo-100 dark:from-blue-900 dark:to-indigo-900 rounded-xl flex items-center justify-center group-hover:scale-110 transition-transform duration-200">
                    <IconComponent className="h-6 w-6 text-blue-600 dark:text-blue-400" />
                  </div>
                  <div className="flex-1">
                    <h3 className="text-base sm:text-lg font-semibold text-gray-900 dark:text-white mb-1">
                      {item.title}
                    </h3>
                    <p className="text-sm text-muted-foreground">
                      {item.description}
                    </p>
                  </div>
                  <div className="text-muted-foreground group-hover:text-muted-foreground dark:group-hover:text-gray-300 transition-colors">
                    <svg className="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M9 5l7 7-7 7" />
                    </svg>
                  </div>
                </div>
              </button>
            );
          })}
        </div>

        {/* 提示信息 */}
        <div className="mt-8 p-4 bg-blue-50 dark:bg-blue-900/20 rounded-lg border border-blue-200 dark:border-blue-800">
          <p className="text-sm text-blue-700 dark:text-blue-300">
            💡 提示：标签系统用于单词本中的单词分类，修改标签会影响单词本视图。
          </p>
        </div>
      </div>

      {/* 外观（浅色 / 深色 / 跟随系统）弹窗 */}
      <ThemeSettingsDialog open={showThemeSettings} onOpenChange={setShowThemeSettings} />

      {/* AI 出题设置弹窗 */}
      <AiSettingsModal
        isOpen={showAiSettings}
        onClose={() => setShowAiSettings(false)}
      />

      {/* 一键复习范围设置弹窗 */}
      <ReviewScopeModal
        isOpen={showReviewScope}
        onClose={() => setShowReviewScope(false)}
      />

      <StudyQueueSettingsDialog open={showStudyQueueSettings} onOpenChange={setShowStudyQueueSettings} />

      {/* 标签管理弹窗 */}
      <TagEditModal
        isOpen={showTagEditModal}
        onClose={() => setShowTagEditModal(false)}
        onTagsUpdate={handleTagsUpdate}
        currentTags={allTagConfigs}
      />

      {/* 系统单词本管理弹窗（仅管理员） */}
      <Dialog open={showSystemWordbooks} onOpenChange={setShowSystemWordbooks}>
        <DialogContent className="w-[95vw] max-w-[95vw] sm:max-w-6xl max-h-[90vh] overflow-y-auto p-0 gap-0">
          <DialogHeader className="px-6 pt-6">
            <DialogTitle>系统单词本管理</DialogTitle>
          </DialogHeader>
          {showSystemWordbooks && <AdminWordbooksPage embedded />}
        </DialogContent>
      </Dialog>
    </div>
  );
}