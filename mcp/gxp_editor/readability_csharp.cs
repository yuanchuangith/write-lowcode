using System;
using System.Linq;
using System.Collections.Generic;
using System.Text.Json;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

internal static class Program
{
    private static readonly HashSet<string> Operations = new HashSet<string> {
        "Where", "Select", "SelectMany", "OrderBy", "OrderByDescending", "ThenBy", "ThenByDescending",
        "GroupBy", "Join", "GroupJoin", "Distinct", "Union", "Intersect", "Except", "Skip", "Take", "Cast", "OfType",
        "Any", "All", "Count", "LongCount", "Sum", "Min", "Max", "Average", "Aggregate",
        "First", "FirstOrDefault", "Single", "SingleOrDefault", "Last", "LastOrDefault"
    };

    private static string Method(InvocationExpressionSyntax call) => call.Expression switch {
        MemberAccessExpressionSyntax member => member.Name.Identifier.ValueText,
        MemberBindingExpressionSyntax member => member.Name.Identifier.ValueText,
        _ => ""
    };
    private static bool Collection(SyntaxNode n) => n is QueryExpressionSyntax ||
        n is InvocationExpressionSyntax call && Operations.Contains(Method(call));
    private static SyntaxNode UnwrapFunction(SyntaxNode node) {
        while (true) {
            if (node.Parent is ParenthesizedExpressionSyntax paren && paren.Expression == node) {
                node = paren;
                continue;
            }
            if (node.Parent is CastExpressionSyntax cast && cast.Expression == node) {
                node = cast;
                continue;
            }
            return node;
        }
    }
    private static bool ImmediatelyInvoked(AnonymousFunctionExpressionSyntax lambda) {
        var expression = UnwrapFunction(lambda);
        return expression.Parent is InvocationExpressionSyntax invocation && invocation.Expression == expression;
    }
    private static bool ExecutedCollectionCallback(AnonymousFunctionExpressionSyntax lambda) {
        var expression = UnwrapFunction(lambda);
        return expression.Parent is ArgumentSyntax argument &&
            argument.Parent is ArgumentListSyntax arguments &&
            arguments.Parent is InvocationExpressionSyntax invocation && Collection(invocation);
    }
    private static bool HasCollection(SyntaxNode node) {
        if (node is AnonymousFunctionExpressionSyntax lambda &&
            !ImmediatelyInvoked(lambda) && !ExecutedCollectionCallback(lambda)) return false;
        if (node is LocalFunctionStatementSyntax) return false;
        return Collection(node) || node.ChildNodes().Any(HasCollection);
    }
    private static int StatementsInCurrentFunction(SyntaxNode node) {
        var count = 0;
        void Visit(SyntaxNode current) {
            foreach (var child in current.ChildNodes()) {
                if (child is StatementSyntax statement && child is not BlockSyntax && child is not EmptyStatementSyntax)
                    count++;
                if (child is AnonymousFunctionExpressionSyntax || child is LocalFunctionStatementSyntax) continue;
                Visit(child);
            }
        }
        Visit(node);
        return count;
    }
    private static int Chain(ExpressionSyntax node) {
        while (node is ParenthesizedExpressionSyntax paren) node = paren.Expression;
        if (node is ConditionalAccessExpressionSyntax access) return Chain(access.Expression) + Chain(access.WhenNotNull);
        if (node is QueryExpressionSyntax query) return Chain(query.FromClause.Expression) + QuerySteps(query.Body) +
            (query.FromClause.Type == null ? 0 : 1);
        if (node is not InvocationExpressionSyntax call) return 0;
        return (Collection(call) ? 1 : 0) + (call.Expression is MemberAccessExpressionSyntax member ? Chain(member.Expression) : 0);
    }
    private static int QuerySteps(QueryBodySyntax body) => body.Clauses.Count + 1 +
        (body.Continuation == null ? 0 : QuerySteps(body.Continuation.Body));
    private static int Branches(SyntaxNode node) => node is BinaryExpressionSyntax binary &&
        (binary.IsKind(SyntaxKind.LogicalAndExpression) || binary.IsKind(SyntaxKind.LogicalOrExpression))
        ? Branches(binary.Left) + Branches(binary.Right) : node is ParenthesizedExpressionSyntax paren ? Branches(paren.Expression) : 1;
    private static string[] Inspect(ExpressionSyntax expression) {
        foreach (var node in expression.DescendantNodesAndSelf()) {
            if (Branches(node) >= 4)
                return new[] {"complex_expression", "单个表达式混合多个判断；使用原生条件保留短路和求值顺序。"};
            if (node is ConditionalExpressionSyntax condition) {
                if (condition.Ancestors().TakeWhile(parent =>
                    parent is not AnonymousFunctionExpressionSyntax lambda ||
                        ImmediatelyInvoked(lambda) || ExecutedCollectionCallback(lambda))
                    .TakeWhile(parent => parent is not LocalFunctionStatementSyntax)
                    .OfType<ConditionalExpressionSyntax>().Any())
                    return new[] {"nested_conditional", "多层三元表达式隐藏业务分支；在原位置使用可见条件。"};
                if (HasCollection(condition))
                    return new[] {"branch_collection_expression", "业务分支和集合计算混在同一表达式；先展示原生分支。"};
            }
            if (node is ExpressionSyntax value && Chain(value) >= 3)
                return new[] {"long_collection_chain", "集合运算链含至少三个步骤；按职责拆成局部计算。"};
            if (node is InvocationExpressionSyntax call && Collection(call) && call.ArgumentList.Arguments.Any(a => HasCollection(a.Expression)))
                return new[] {"nested_collection_operation", "集合计算内部再次筛选或聚合；拆出清楚的原生步骤。"};
            if (node is QueryExpressionSyntax query && (query.Body.Clauses.OfType<FromClauseSyntax>().Any() ||
                HasCollection(query.Body)))
                return new[] {"nested_collection_operation", "查询内部再次遍历、筛选或聚合集合；拆出清楚的原生步骤。"};
            if (node is AnonymousFunctionExpressionSyntax lambda && lambda.Body is BlockSyntax body &&
                StatementsInCurrentFunction(body) > 1)
                return new[] {"business_block_expression", "表达式包含多语句业务函数；使用原生条件、调用和赋值步骤。"};
        }
        return null;
    }

    private static int Main() {
        try { return Analyze(); }
        catch (JsonException) { Console.Error.WriteLine("readability_input_invalid"); return 2; }
        catch (InvalidOperationException) { Console.Error.WriteLine("readability_input_invalid"); return 2; }
        catch (KeyNotFoundException) { Console.Error.WriteLine("readability_input_invalid"); return 2; }
    }

    private static int Analyze() {
        // JSON is a UTF-8 byte protocol. Console.In/Out use the Windows console
        // code page even when redirected and can corrupt Chinese source text.
        using var input = Console.OpenStandardInput();
        using var document = JsonDocument.Parse(input);
        var findings = new List<object>();
        foreach (var job in document.RootElement.EnumerateArray()) {
            string code = job.GetProperty("code").GetString() ?? throw new InvalidOperationException();
            string groupKey = job.GetProperty("group_key").GetString() ?? throw new InvalidOperationException();
            string nodeKey = job.GetProperty("node_key").GetString() ?? throw new InvalidOperationException();
            string fieldPath = job.GetProperty("field_path").GetString() ?? throw new InvalidOperationException();
            string[] issue;
            var expression = SyntaxFactory.ParseExpression(code, options: new CSharpParseOptions(LanguageVersion.Preview));
            if (job.TryGetProperty("inspection", out var inspection) && inspection.GetString() == "throw") {
                SyntaxNode syntax = expression;
                if (syntax.GetDiagnostics().Any(d => d.Severity == DiagnosticSeverity.Error))
                    syntax = SyntaxFactory.ParseStatement("{" + code + "}", options: new CSharpParseOptions(LanguageVersion.Preview));
                issue = syntax.GetDiagnostics().Any(d => d.Severity == DiagnosticSeverity.Error)
                    ? new[] {"expression_unverified", "自定义执行代码的异常出口无法静态分析。"}
                    : syntax.DescendantNodesAndSelf().Any(n => n is ThrowStatementSyntax || n is ThrowExpressionSyntax)
                        ? new[] {"throw_expression", "自定义执行代码包含抛错出口。"} : null;
            }
            else if (expression.GetDiagnostics().Any(d => d.Severity == DiagnosticSeverity.Error))
                issue = new[] {"expression_unverified", "表达式无法静态分析；修复表达式后重新规划。"};
            else issue = Inspect(expression);
            if (issue != null) findings.Add(new {
                rule = issue[0], status = "failed", reason = issue[1],
                group_key = groupKey,
                node_key = nodeKey,
                field_path = fieldPath
            });
        }
        byte[] output = JsonSerializer.SerializeToUtf8Bytes(findings);
        using var stream = Console.OpenStandardOutput();
        stream.Write(output, 0, output.Length);
        return 0;
    }
}
