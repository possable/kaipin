from django.http import JsonResponse


class ViewerReadOnlyMiddleware:
    """「查看」角色只读：项目、阶段、任务、提醒相关的写请求一律拒绝。

    模型/视图里的权限判断已经对 viewer 做了拒编辑；这一层是兜底，
    防止以后新增接口漏判，或者把某个已有负责人改成查看角色后还能改数据。
    个人待办、登录等 /accounts/ 下的操作不受影响。
    """

    READONLY_PREFIXES = ('/products/', '/reminders/')
    SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method not in self.SAFE_METHODS:
            user = getattr(request, 'user', None)
            profile = None
            if user is not None and user.is_authenticated:
                profile = getattr(user, 'profile', None)
            if (
                profile is not None
                and profile.is_viewer
                and request.path.startswith(self.READONLY_PREFIXES)
            ):
                return JsonResponse(
                    {'error': '当前账号是查看权限，不能执行此操作'},
                    status=403,
                )
        return self.get_response(request)
